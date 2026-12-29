import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID

import pytest

from workbench.batch_plan import preview
from workbench.batch_store import SNAPSHOT_TTL, StoreError, load_snapshot
from workbench.manifest import scan
from workbench.mcp_contract import result
from workbench.tests.test_batch_plan import source


def concurrently(call, left, right):
    gate = Barrier(2)

    def invoke(args):
        gate.wait(timeout=5)
        try:
            return call(args)
        except StoreError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as threads:
        return list(threads.map(invoke, (left, right)))


def test_distinct_instructions_and_replay(tmp_path):
    from workbench.batch_commands import accept
    from workbench.batch_store import bump

    c, _ = source(tmp_path, [("a", 1, 3), ("b", 5, 6), ("single", 1, 1)])
    root = tmp_path / "input"
    (root / "loose.mp4").write_bytes(b"synthetic")
    manifest = scan(c.db, root, (root,), 100)
    manifest_id = manifest["manifest_id"]
    first_group = manifest["summary"]["groups"][0]
    params = dict(manifest_id=manifest_id, limit=1, defaults={"highlights": {"variants": []}},
                  retry_policy={"transfer_retries": 1})
    one = preview(c, params, 101)
    two = preview(c, params, 101)
    request = dict(plan_id=one["plan_id"], request_id="first")
    responses = concurrently(lambda args: accept(c, "start_batch", args, 102), request, request)
    first = responses[0]
    assert first == responses[1]
    assert result(first, [], None, name="start_batch")["ok"]
    assert first["revision"] == 1 and first["state"] == "queued" and first["reused"] is False
    assert first["accepted_count"] == 2 and first["skipped_count"] == 1
    assert UUID(first["batch_id"]).version == 4
    with pytest.raises(StoreError, match="IDEMPOTENCY_CONFLICT"):
        accept(c, "start_batch", dict(request, plan_id=two["plan_id"]), 102)
    second = accept(c, "start_batch", dict(plan_id=two["plan_id"], request_id="second"), 102)
    assert second["batch_id"] != first["batch_id"]

    with c.db.tx() as con:
        row = con.execute("SELECT * FROM mcp_batches WHERE id=?", (first["batch_id"],)).fetchone()
        tasks = con.execute("SELECT * FROM mcp_tasks WHERE batch_id=? ORDER BY rowid",
                            (first["batch_id"],)).fetchall()
        assert [task["state"] for task in tasks] == ["queued", "queued", "skipped"]
        assert len({UUID(task["id"]) for task in tasks}) == 3
        assert json.loads(tasks[2]["payload"])["skip_reasons"] == [
            {"branch": "mix", "code": "MIX_REQUIRES_TWO_EPISODES"},
        ]
        operations = con.execute("SELECT op.* FROM mcp_operations op JOIN mcp_tasks task "
                                 "ON op.task_id=task.id WHERE task.batch_id=? ORDER BY op.rowid",
                                 (first["batch_id"],)).fetchall()
        assert [(op["task_id"], op["kind"], op["state"]) for op in operations] == [
            (task["id"], "import", "queued") for task in tasks[:2]
        ]
        assert all(json.loads(op["payload"])["retry_policy"]["transfer_retries"] == 1
                   for op in operations)
        assert json.loads(row["payload"])["issues"][0]["code"] == "UNGROUPED_FILE"
        assert con.execute("SELECT count(*) FROM mcp_batches").fetchone()[0] == 2
        assert con.execute("SELECT count(*) FROM mcp_requests").fetchone()[0] == 2
        assert con.execute("SELECT count(*) FROM series").fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0
        assert bump(con, first["batch_id"], 103) == 2

    expired = 101 + SNAPSHOT_TTL
    assert accept(c, "start_batch", request, expired) == first
    alias_request = dict(request, request_id="alias")
    assert accept(c, "start_batch", alias_request, expired) == dict(first, revision=2, reused=True)
    frozen = load_snapshot(c.db, row["snapshot_id"], "plan", expired)
    assert frozen["series"] == [json.loads(task["payload"]) for task in tasks]
    assert frozen["issues"] == json.loads(row["payload"])["issues"]

    import_args = dict(manifest_id=manifest_id, series_id=first_group["series_id"],
                       request_id="import", retry_policy={"transfer_retries": 0})
    imported = accept(c, "import_series", import_args, 104)
    assert result(imported, [], None, name="import_series")["ok"]
    assert accept(c, "import_series", dict(import_args, retry_policy={
        "service_retries": 3, "transfer_retries": 0,
    }), expired) == imported
    with pytest.raises(StoreError, match="IDEMPOTENCY_CONFLICT"):
        accept(c, "import_series", dict(import_args, request_id="first"), expired)

    task_id, batch_id = imported["task_id"], imported["batch_id"]
    start_args = dict(task_id=task_id, fingerprint="sealed", request_id="start",
                      options={"mix": {"mode": "produce_n", "count": 1}},
                      retry_policy={"transfer_retries": 3, "production_retries": 0})
    with pytest.raises(StoreError, match="REVISION_CONFLICT"):
        accept(c, "start_series", start_args, 105)
    with c.db.tx() as con:
        con.execute("UPDATE mcp_tasks SET state='ready',fingerprint=?,revision=revision+1 WHERE id=?",
                    (start_args["fingerprint"], task_id))
        con.execute("UPDATE mcp_batches SET state='ready' WHERE id=?", (batch_id,))
        con.execute("UPDATE mcp_operations SET state='completed' WHERE task_id=?", (task_id,))
        assert bump(con, batch_id, 106) == 2
    with pytest.raises(StoreError, match="SOURCE_CHANGED"):
        accept(c, "start_series", dict(start_args, fingerprint="wrong"), 107)

    start_responses = concurrently(lambda args: accept(c, "start_series", args, expired),
                                   start_args, dict(start_args, request_id="competing-start"))
    started = next(response for response in start_responses if isinstance(response, dict))
    assert "REVISION_CONFLICT" in start_responses
    assert result(started, [], None, name="start_series")["ok"]
    assert started["batch_id"] == batch_id and started["revision"] == 3
    assert started["options"]["mix"]["max_files"] == 1
    assert started["retry_policy"]["transfer_retries"] == 0
    assert started["retry_policy"]["production_retries"] == 0
    winning_args = start_args if start_responses[0] == started else dict(start_args, request_id="competing-start")
    assert accept(c, "start_series", winning_args, expired + 1) == started
    with c.db.tx(write=False) as con:
        task = con.execute("SELECT * FROM mcp_tasks WHERE id=?", (task_id,)).fetchone()
        assert (task["batch_id"], task["state"], task["fingerprint"], task["revision"]) == (
            batch_id, "queued", "sealed", 3,
        )
        assert con.execute("SELECT count(*) FROM mcp_tasks WHERE batch_id=?", (batch_id,)).fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM mcp_operations WHERE task_id=?", (task_id,)).fetchone()[0] == 1


def test_acceptance_validation_and_rollback(tmp_path):
    from sqlite3 import IntegrityError

    from workbench.batch_commands import accept

    c, manifest = source(tmp_path, [("a", 1, 2), ("single", 1, 1)])
    manifest_id = manifest["manifest_id"]
    unavailable = preview(c, dict(manifest_id=manifest_id,
                                  series_ids=[manifest["summary"]["groups"][1]["series_id"]],
                                  defaults={"highlights": {"variants": []}}), 101)
    usable = preview(c, dict(manifest_id=manifest_id), 101)
    args = dict(plan_id=usable["plan_id"], request_id="usable")
    with pytest.raises(StoreError, match="UNSUPPORTED_OPTIONS"):
        accept(c, "start_batch", dict(args, plan_id=unavailable["plan_id"]), 102)
    with pytest.raises(StoreError, match="PLAN_EXPIRED"):
        accept(c, "start_batch", args, 101 + SNAPSHOT_TTL)
    c.device = "cpu"
    with pytest.raises(StoreError, match="DEVICE_MISMATCH"):
        accept(c, "start_batch", args, 102)
    c.device = "gpu"

    with c.db.tx() as con:
        con.execute("""CREATE TRIGGER fail_request BEFORE INSERT ON mcp_requests
            BEGIN SELECT RAISE(ABORT, 'test transaction'); END""")
    with pytest.raises(IntegrityError, match="test transaction"):
        accept(c, "start_batch", args, 102)
    with c.db.tx() as con:
        for table in ("mcp_batches", "mcp_tasks", "mcp_operations", "mcp_requests"):
            assert con.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM mcp_snapshots WHERE parent_id IS NOT NULL").fetchone()[0] == 0
        con.execute("DROP TRIGGER fail_request")
    assert accept(c, "start_batch", args, 102)["accepted_count"] == 2
