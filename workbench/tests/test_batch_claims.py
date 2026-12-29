from collections import Counter
from uuid import uuid4

from workbench import batch_claims as claims
from workbench.batch_commands import accept
from workbench.batch_import import import_step
from workbench.batch_plan import preview
from workbench.batch_store import link_task
from workbench.library import Library
from workbench.manifest import scan
from workbench.retention import Retention, DAY
from workbench.tests.test_batch_commands import concurrently
from workbench.tests.test_batch_plan import source


def setup(tmp_path):
    c, _ = source(tmp_path, [("show", 1, 15)])
    c.bindings = {"a": "gpu-a", "b": "gpu-b"}
    c.library = Library(c.db, lambda *_: 12, "test")
    root = tmp_path / "input"
    for path in root.rglob("*.mp4"):
        path.write_bytes(b"0000ftyp" + path.name.encode())
    manifest = scan(c.db, root, (root,), 100)

    def make(count=10, retries=1, highlights=None):
        mix = {"mode": "produce_n", "count": count} if count else {"mode": "all"}
        plan = preview(c, dict(manifest_id=manifest["manifest_id"],
                               defaults=dict(mix=mix, highlights=highlights or {}),
                               retry_policy=dict(production_retries=retries)), 100)
        batch = accept(c, "start_batch", dict(plan_id=plan["plan_id"], request_id=str(uuid4())), 101)
        with c.db.tx(False) as con:
            task = con.execute("SELECT id FROM mcp_tasks WHERE batch_id=?", (batch["batch_id"],)).fetchone()[0]
        for i in range(16):
            assert import_step(c, task, (root,), 102+i)
        return task

    return c, make


def finish(db, task, report=True):
    with db.tx() as con:
        con.execute("UPDATE mcp_operations SET state='completed',work_key=NULL WHERE task_id=?", (task,))
        con.execute("UPDATE mcp_tasks SET state='completed' WHERE id=?", (task,))
        con.execute("UPDATE mcp_batches SET state='completed' WHERE id IN "
                    "(SELECT batch_id FROM mcp_tasks WHERE id=?)", (task,))
        if report:
            con.execute("INSERT INTO mcp_reports SELECT b.id,b.revision,130,'{}' FROM mcp_batches b "
                        "JOIN mcp_tasks t ON t.batch_id=b.id WHERE t.id=?", (task,))


def test_overlap_and_retention_race(tmp_path):
    c, make = setup(tmp_path)
    db = c.db
    cleaner = Retention(c.library)
    tasks = [make(retries=0), make()]
    results = concurrently(lambda t: claims.reserve(c, t, 120), *tasks)
    assert sorted(sum(row["action"] == "produce" for row in rows) for rows in results) == [0, 11]
    producer, follower = sorted(results, key=lambda rows: rows[0]["action"], reverse=True)
    assert [r["owner_id"] for r in follower] == [r["id"] for r in producer]
    assert all(r["retry_policy"] == producer[0]["retry_policy"] for r in follower)
    assert claims.reserve(c, tasks[0], 121) == results[0]
    full = claims.reserve(c, make(None), 122)
    assert Counter(r["action"] for r in full) == {"produce": 29, "follow": 11}
    reverse = make(5)
    assert all(r["action"] == "follow" for r in claims.reserve(c, reverse, 123))
    owner = producer[0]["task_id"]
    with db.tx(False) as con:
        master = con.execute("SELECT desk_task FROM mcp_links WHERE task_id=?", (owner,)).fetchone()[0]
    child = c.library.reuse(master, 1, 2, "child")
    with db.tx() as con:
        link_task(con, owner, child, "mix", 125)
    db.confirm(child, db.view(child)["plan"]["fingerprint"], {"sides": ["a"]}, c.bindings)
    db.update(db.view(child)["latest"][0]["id"], "done")
    with db.tx() as con:
        cleaner.schedule(con)
    finish(db, owner, False)
    claims.release_holds(db, owner, 130)
    cleaner.drain()
    assert not c.library.stats(child)["closed"]
    finish(db, owner)
    claims.release_holds(db, owner, 131)
    cleaner.drain()
    assert (db.sources / master).exists()
    for task in {follower[0]["task_id"], full[0]["task_id"], reverse}:
        finish(db, task)
        claims.release_holds(db, task, 132)
    cleaner.drain()
    claims.release_holds(db, owner, 133)
    cleaner.drain()
    for key in (master, child):
        assert not (db.sources / key).exists()
        assert c.library.stats(key)["released"]
        assert sum(e["type"] == "sources_released" for e in db.events(key)) == 1


def test_stale_owner_partial_conflict_and_new_target(tmp_path, monkeypatch):
    c, make = setup(tmp_path)
    first = claims.reserve(c, make(), 119)
    target = make(None, highlights={"target": {"mode": "fixed", "count": 3}})
    original = claims.find_many
    calls = []

    def racing(*args):
        results = original(*args)
        if not calls:
            with c.db.tx() as con:
                con.execute("UPDATE mcp_operations SET state='unknown',revision=revision+1 WHERE id=?",
                            (first[0]["id"],))
        calls.append(True)
        return results

    monkeypatch.setattr(claims, "find_many", racing)
    rows = claims.reserve(c, target, 121)
    assert len(calls) == 2
    assert Counter(r["state"] for r in rows) == {"skipped": 1, "subscribed": 9, "queued": 30}
    skipped, = [r for r in rows if r["state"] == "skipped"]
    assert skipped["origin"]["op_id"] == first[0]["id"]
    assert skipped["reason"] == "HISTORY_CONFLICT"
    assert rows[-1]["unit"]["target"] == 3 and rows[-1]["action"] == "produce"


def test_web_analysis_pinned_until_publication(tmp_path):
    c, make = setup(tmp_path)
    db = c.db
    policy = Retention(c.library)
    task = make(None)
    with db.tx(False) as con:
        key = con.execute("SELECT desk_task FROM mcp_links WHERE task_id=?", (task,)).fetchone()[0]
    child = c.library.reuse(key, 1, 2, "web")
    db.confirm(child, db.view(child)["plan"]["fingerprint"], {"sides": ["a"]}, c.bindings)
    rows = claims.reserve(c, task, 120)
    follow, = [r for r in rows if r["action"] == "follow"]
    assert follow["owner_id"] is None and follow["origin"]["desk_task"] == child
    db.update(db.view(child)["latest"][0]["id"], "done")
    policy.drain()
    assert c.library.stats(child)["released"]
    with db.tx() as con:
        con.execute("UPDATE retention SET ended=1 WHERE task=?", (child,))
    finish(db, task, False)
    claims.release_holds(db, task, 130)
    policy.prune(child, 31 * DAY)
    assert not c.library.stats(child)["analysis_expired"]
    finish(db, task)
    claims.release_holds(db, task, 131)
    policy.prune(child, 31 * DAY)
    assert c.library.stats(child)["analysis_expired"]


def test_cancel_ready_draft(tmp_path, monkeypatch):
    import json

    import pytest
    from fastapi.testclient import TestClient

    from workbench import batch_import as imp, intake
    from workbench.batch_store import StoreError
    from workbench.tests.test_batch_import import VIDEO, drain, one, sheet
    from workbench.web import create

    c, _, manifest = sheet(tmp_path)
    monkeypatch.setattr(intake, "probe", lambda *_: 2)
    monkeypatch.setattr(imp, "sleep", lambda _: None)
    monkeypatch.setattr(imp, "remote", lambda *a, **kw: (v for v in [VIDEO]))

    def key(task):
        with c.db.tx(False) as con:
            return con.execute("SELECT desk_task FROM mcp_links WHERE task_id=?", (task,)).fetchone()[0]

    def start(row):
        return accept(c, "start_series", dict(task_id=row["id"], fingerprint=row["fingerprint"],
                      request_id=str(uuid4()), options={"mix": {"mode": "off"}}), 125)

    with TestClient(create(c, tmp_path / "output", 8100), base_url="http://127.0.0.1:8100",
                    headers={"x-workbench": "1"}) as api:
        task = one(c, manifest)
        row = drain(c, task, (tmp_path,))
        master = key(task)
        assert api.post(f"/api/{master}/cancel").status_code == 200
        assert not (c.db.sources / master).exists()
        assert c.db.view(master)["sealed"]
        with c.db.tx(False) as con:
            saved = con.execute("SELECT * FROM mcp_tasks WHERE id=?", (task,)).fetchone()
            assert saved["state"] == "skipped" and saved["revision"] == row["revision"] + 1
            assert json.loads(saved["payload"])["skip_reasons"][0]["code"] == "DRAFT_CANCELLED"
            assert con.execute("SELECT state FROM mcp_batches WHERE id=?", (row["batch_id"],)).fetchone()[0] == "failed"
        with pytest.raises(StoreError, match="REVISION_CONFLICT"):
            start(row)

        owner = one(c, manifest, "owner")
        with monkeypatch.context() as patch:
            def interrupt(*args, **kwargs):
                raise SystemExit
            patch.setattr(imp, "remote", interrupt)
            with pytest.raises(SystemExit):
                import_step(c, owner, (tmp_path,), 103)
        subscriber = one(c, manifest, "subscriber")
        assert drain(c, subscriber, (tmp_path,))["state"] == "importing"
        assert drain(c, owner, (tmp_path,))["state"] == "ready"
        assert api.post(f"/api/{key(owner)}/cancel").status_code == 422
        assert (c.db.sources / key(owner)).exists()
        ready = drain(c, subscriber, (tmp_path,))
        assert ready["state"] == "ready"
        assert api.post(f"/api/{key(owner)}/cancel").status_code == 200
        assert not (c.db.sources / key(owner)).exists()
        start(ready)
        assert api.post(f"/api/{key(subscriber)}/cancel").status_code == 422
        assert (c.db.sources / key(subscriber)).exists()

        race = one(c, manifest, "race")
        ready = drain(c, race, (tmp_path,))
        native = key(race)
        cancel_result, start_result = concurrently(
            lambda cancel: api.post(f"/api/{native}/cancel").status_code if cancel else start(ready),
            True, False,
        )
        if cancel_result == 200:
            assert start_result == "REVISION_CONFLICT"
            assert not (c.db.sources / native).exists()
        else:
            assert cancel_result == 422 and isinstance(start_result, dict)
            assert (c.db.sources / native).exists()
