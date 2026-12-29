import asyncio
from uuid import UUID

import pytest

from workbench import batch_view as view
from workbench.batch_commands import accept
from workbench.batch_plan import preview
from workbench.batch_report import publish_report
from workbench.batch_retry import record_issue
from workbench.batch_store import StoreError, bump
from workbench.intake import draft
from workbench.ledger import Ledger
from workbench.mcp_contract import result, validate_call
from workbench.tests.test_batch_plan import source


def batch(tmp_path, single=False):
    c, manifest = source(tmp_path, [("Alpha", 1, 3)] if single else
                         [("Alpha", 1, 3), ("Beta", 2, 3), ("Solo", 1, 1)])
    plan = preview(c, dict(manifest_id=manifest["manifest_id"],
                           defaults={"highlights": {"variants": []}}), 101)
    return c.db, accept(c, "start_batch", dict(plan_id=plan["plan_id"], request_id="abc"), 102)["batch_id"]


def change(db, ref, state):
    with db.tx() as con:
        con.execute("UPDATE mcp_tasks SET state=?,updated=108 WHERE batch_id=? AND state!='skipped'",
                    (state, ref))
        return bump(con, ref, 108)


def read(db, name, **args):
    data = view.query(db, name, validate_call(name, args))
    assert result(data, [], None, name=name)["ok"]
    return data


def test_revision_wait_and_status(tmp_path):
    db, ref = batch(tmp_path)
    change(db, ref, "completed")
    assert not view.project(db, ref, 109)["settled"]
    rev = change(db, ref, "running")
    data = read(db, "get_batch", batch_id=ref, state="skipped")
    assert data["state"] == "running" and data["summary"]["total"] == 3
    assert [item["title"] for item in data["items"]] == ["Solo"]
    assert read(db, "list_batches", request_id="abc", query="ALP")["items"][0]["batch_id"] == ref
    assert not read(db, "list_batches", request_id="ABC")["items"]

    async def exercise():
        async def wait(previous, ledger=db):
            reply = await view.wait_batch(ledger, dict(batch_id=ref, after_revision=previous, timeout_s=1))
            assert result(reply, [], None, name="wait_batch")["ok"]
            return reply

        assert (await wait(0))["changed"]
        timeout = await wait(rev)
        assert not timeout["changed"] and not timeout["settled"] and timeout["revision"] == rev
        cancelled, *pending = [asyncio.create_task(wait(rev)) for _ in range(3)]
        await asyncio.sleep(.05)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        updated = change(db, ref, "verifying")
        for reply in await asyncio.gather(*pending):
            assert reply["revision"] == updated and reply["changed"]
        assert (await wait(rev, Ledger(db.root)))["revision"] == updated
        change(db, ref, "completed")
        publish_report(db, ref, 110)
        settled = await wait(updated)
        assert settled["settled"] and settled["summary"]["state"] == "partial"

    asyncio.run(exercise())


@pytest.mark.parametrize("state", ["ready", "blocked", "completed", "failed", "partial"])
def test_stop_requires_report(tmp_path, state):
    db, ref = batch(tmp_path, True)
    rev = change(db, ref, state)
    if state == "ready":
        # Import-only work persists ready in the task transition transaction.
        with db.tx() as con:
            con.execute("UPDATE mcp_batches SET state='ready' WHERE id=?", (ref,))
        assert not view.project(db, ref, 108)["settled"]
    published = publish_report(db, ref, 109)
    assert published == publish_report(db, ref, 110)
    data = read(db, "get_batch", batch_id=ref)
    assert data["settled"] and data["state"] == state and not data["stale"]
    assert data["revision"] == published["revision"] == rev + 1
    assert data["updated_at"] == "1970-01-01T00:01:49+00:00"
    changed = asyncio.run(view.wait_batch(db, dict(batch_id=ref, after_revision=rev)))
    assert changed["settled"] and changed["changed"] and changed["revision"] == rev + 1
    reply = asyncio.run(view.wait_batch(db, dict(batch_id=ref, after_revision=data["revision"])))
    assert reply["settled"] and not reply["changed"]


def test_pages_and_scope(tmp_path):
    db, ref = batch(tmp_path)
    data = read(db, "get_batch", batch_id=ref, limit=1)
    cursor = data["next_cursor"]
    with db.tx(False) as con:
        op = con.execute("SELECT id FROM mcp_operations ORDER BY rowid").fetchone()[0]
    issue = record_issue(db, op, "TRANSFER_FAILED", [], 110)
    change(db, ref, "running")
    more = read(db, "get_batch", batch_id=ref, limit=1, cursor=cursor)
    assert more["revision"] == 1 and more["items"][0]["title"] == "Beta"
    with pytest.raises(StoreError, match="CURSOR_EXPIRED"):
        read(db, "get_batch", batch_id=ref, limit=1, cursor=cursor, state="running")
    task = data["items"][0]["task_id"]
    problem = read(db, "list_issues", batch_id=ref, task_id=task)["items"][0]
    assert problem["issue_id"] == issue and problem["remaining"]["transfer"] == 3
    assert len(read(db, "get_task", task_id=task, detail="episodes")["items"]) == 3
    assert not read(db, "get_task", task_id=task, detail="attempts")["items"]
    web = db.add(draft("Web", 1, ["ep1.mp4", "ep2.mp4"]))
    item, = read(db, "list_tasks", query="web")["items"]
    assert item["source"] == "web" and not item["actions"] and UUID(item["task_id"]).hex == web
    assert not read(db, "list_tasks", query="web", batch_id=ref)["items"]
    history = read(db, "get_task", task_id=item["task_id"])
    assert history["actions"] == [] and history["summary"]["progress"]["unknown_reason"]


def test_progress_and_web_redaction(tmp_path):
    db, ref = batch(tmp_path, True)
    task = read(db, "list_tasks", batch_id=ref)["items"][0]["task_id"]
    item = read(db, "get_task", task_id=task)
    assert len(item["items"]) == 3 and item["summary"]["branches"] == {"mix": 3}
    with db.tx() as con:
        con.execute("""INSERT INTO mcp_operations(id,task_id,kind,state,created,updated,payload)
                       VALUES ('one',?,'transfer','completed',108,108,'{"index":1}')""", (task,))
        bump(con, ref, 108)
    change(db, ref, "importing")
    progress = read(db, "get_task", task_id=task)["summary"]["progress"]
    assert progress["received"] == 1 and progress["episode_count"] == 3
    assert progress["unknown_reason"] and "percent" not in progress
    plan = draft("History", 1, ["ep1.mp4", "ep2.mp4"])
    key = db.add(plan)
    db.seal(key, dict(plan, fingerprint="abc"))
    db.confirm(key, "abc", dict(sides=["a"], total=1), {"a": "private-url"})
    with db.tx() as con:
        con.execute("UPDATE attempts SET state='resource',why='private-url' WHERE task=?", (key,))
    history = read(db, "get_task", task_id=str(UUID(key)), detail="attempts")
    assert "private-url" not in str(history)
    assert history["items"][0]["state"] == "resource"
    assert history["summary"]["progress"]["next_check_at"]
    assert history["summary"]["progress"]["reason"] == "resource"
