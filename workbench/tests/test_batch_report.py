import json
from pathlib import Path

import pytest

from workbench import batch_report as report
from workbench.batch_claims import reserve
from workbench.batch_dispatch import dispatch_step
from workbench.batch_outputs import verify_outputs
from workbench.batch_store import StoreError
from workbench.ledger import Ledger, pack
from workbench.mcp_contract import result
from workbench.tests.test_batch_claims import setup
from workbench.tests.test_batch_dispatch import engine
from workbench.tests.test_batch_outputs import films, high_films


def batch(db, task):
    with db.tx(False) as con:
        return con.execute("SELECT batch_id FROM mcp_tasks WHERE id=?", (task,)).fetchone()[0]


def price(amount, calls):
    return dict(timings=dict(model_cost=dict(requests=calls, metered_requests=calls,
                                             estimated_cny=amount)))


def test_charge_once_and_publish_atomically(tmp_path, monkeypatch):
    c, make = setup(tmp_path)
    db = c.db
    task = make(1)
    ref = batch(db, task)
    scope = dict(batch_id=ref)
    dispatch_step(c, task, 120)
    _, high = reserve(c, task, 121)
    a = dict(items=[dict(job="j1")]*2, history=dict(j1=dict(usage=dict(
        api_calls=2, estimated_cost_cny="1.20", unpriced_calls=0))))
    with db.tx() as con:
        con.execute("""UPDATE attempts SET sent=125,finished=135,checked=135,state='done',
                       batch='j1',live=? WHERE side='a'""", (pack(a),))
        con.execute("""UPDATE attempts SET sent=127,finished=137,checked=137,state='done',
                       batch='dual',live=? WHERE side='b'""", (pack(price("0.65", 4)),))
        for n, identity, cost, checked in [(2, "dual", "0.40", 132), (3, "failed", "0.10", 134)]:
            con.execute("""INSERT INTO attempts(task,side,attempt,binding,action,state,sent,
                            finished,checked,batch,live) VALUES(?,'b',?,'gpu-b','submit','done',
                            127,?,?,?,?)""", (high["desk_task"], n, checked, checked, identity,
                                              pack(dict(price(cost, 1), native="failed"))))
    current = report.summarize(db, scope, 139)
    assert current["costs"]["estimated_cny"] == "1.95"
    assert current["costs"]["calls"] == 7 and not current["costs"]["partial"]
    assert not current["final"] and current["summary"]["elapsed_ms"] == 38000
    assert current["series"][0]["timing"]["execution_ms"] == 12000
    with pytest.raises(StoreError, match="REVISION_CONFLICT"):
        report.publish_report(db, ref, 139)
    with db.tx() as con:
        con.execute("UPDATE attempts SET live='{}' WHERE side='a'")
    partial = report.summarize(db, scope, 140)["costs"]
    assert partial["partial"] and partial["estimated_cny"] == "0.75" and partial["missing_sources"]
    assert "仅已知费用" in report.summarize(db, scope, 140)["narrative"]
    with db.tx() as con:
        con.execute("UPDATE attempts SET live='{}'")
    unknown = report.summarize(db, scope, 140)["costs"]
    assert unknown["estimated_cny"] is None and unknown["partial"]
    with db.tx() as con:
        con.execute("UPDATE mcp_tasks SET state='failed',updated=142")
        con.execute("UPDATE mcp_operations SET state='failed' WHERE kind IN ('mix','highlights')")
        con.execute("UPDATE mcp_batches SET revision=revision+1,updated=142")
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("interrupted")

        patch.setattr(Path, "rename", fail)
        with pytest.raises(OSError):
            report.publish_report(db, ref, 143)
    assert not list((db.root / "output").rglob("report.json"))
    assert not report.get_report(db, dict(scope=scope))["paths"]
    db = Ledger(db.root)
    saved = report.publish_report(db, ref, 144)
    assert saved == report.publish_report(db, ref, 150)
    assert saved["summary"]["elapsed_ms"] == 41000
    p, text = (Path(path) for path in saved["paths"])
    assert p.parent == text.parent and json.loads(p.read_text("utf-8")) == saved
    assert "以供应商账单为准" in text.read_text("utf-8")
    with db.tx(False) as con:
        assert tuple(con.execute("""SELECT state,b.revision,r.revision FROM mcp_batches b
                     JOIN mcp_reports r ON r.batch_id=b.id""").fetchone()) == (
                         "failed", saved["revision"], saved["revision"])
    assert result(report.get_report(db, dict(scope=scope)), [], None, name="get_report")["ok"]


@pytest.mark.parametrize("late", [False, True])
def test_owned_followed_reused_and_paginated(tmp_path, late):
    c, make = setup(tmp_path)
    db = c.db
    high = dict(target=dict(mode="fixed", count=1))
    producer, sub = [make(1, highlights=high) for _ in range(2)]
    posts = []
    replies = engine(c, posts)
    for t in ([producer] if late else [producer, sub]):
        assert dispatch_step(c, t, 120)
    c.step(130)
    first, _ = reserve(c, producer, 131)
    job = first["origin"]["batch"]
    path, = films(c, first, [dict(job_id=job, first_episode=first["unit"]["first"])])
    c.step(150)
    if late:
        assert dispatch_step(c, sub, 150)
        mix, _ = reserve(c, sub, 150)
        assert mix["owner_id"] == first["id"]
    with db.tx() as con:
        usage = dict(api_calls=2, estimated_cost_cny="1.20", unpriced_calls=0)
        con.execute("""UPDATE attempts SET live=json_set(json_remove(live,'$.history_pending'),
                       '$.history',json(?)) WHERE side='a'""", (pack({job: dict(usage=usage)}),))
    assert verify_outputs(c, producer, 151)["state"] == "running"
    interim = report.summarize(db, dict(task_id=producer), 152)
    assert interim["series"][0]["files"][0]["path"] == str(path)
    assert not interim["final"] and interim["costs"]["partial"]
    assert interim["costs"]["estimated_cny"] == "1.20"
    assert verify_outputs(c, sub, 152)["state"] == "verifying"
    _, last = reserve(c, producer, 153)
    reply = replies["/batches/" + last["origin"]["batch"]]
    high_films(c, last, reply)
    reply["timings"].update(price("0.65", 4)["timings"])
    c.step(170)
    for t in (producer, sub):
        assert verify_outputs(c, t, 171)["state"] == "completed"
    reuse = make(1, highlights=high)
    assert dispatch_step(c, reuse, 179)
    assert verify_outputs(c, reuse, 180)["state"] == "completed"
    for t in (producer, sub, reuse):
        published = report.publish_report(db, batch(db, t), 183)
        assert published["summary"]["verified"] == 3
        assert published["summary"]["reused"] == (0 if t == producer else 3)
        actual = "costs" if t == producer else "historical_costs"
        assert published[actual]["estimated_cny"] == "1.85"
        assert published["costs"]["estimated_cny"] == ("1.85" if t == producer else "0")
        assert published["costs"]["calls"] == (6 if t == producer else 0)
        assert len(published["meters"]) == 2
        assert {op["meter_ref"] for op in published["series"][0]["operations"]} == {
            r["meter_ref"] for r in published["meters"]}
    args = dict(scope=dict(task_id=producer), detail="costs", limit=1)
    before = db.file.read_bytes()
    one = report.get_report(db, args)
    two = report.get_report(db, dict(args, cursor=one["next_cursor"]))
    assert {r["engine"] for r in one["items"] + two["items"]} == {"a", "b"}
    assert one["costs"] == two["costs"] and two["next_cursor"] is None
    with pytest.raises(StoreError, match="CURSOR_EXPIRED"):
        report.get_report(db, dict(args, scope=dict(task_id=sub), cursor=one["next_cursor"]))
    assert len(posts) == 2 and db.file.read_bytes() == before


def test_unknown_retries_blocked_and_resume(tmp_path, monkeypatch):
    from workbench.batch_recovery import recovery_step
    from workbench.tests.test_batch_recovery import lost

    c, make = setup(tmp_path)
    task, posts, _, _ = lost(c, make, None)
    db = c.db
    ref = batch(db, task)
    for now in range(135, 181):
        recovery_step(c, now)
    with monkeypatch.context() as patch:
        rename = Path.rename

        def crash_after_rename(self, dest):
            rename(self, dest)
            raise OSError("after rename")

        patch.setattr(Path, "rename", crash_after_rename)
        with pytest.raises(OSError):
            report.publish_report(db, ref, 181.125)
    old = report.publish_report(Ledger(db.root), ref, 183)
    assert old["state"] == "blocked" and not old["final"]
    assert old["summary"]["elapsed_ms"] == 80125
    assert old["series"][0]["retries"]["reconcile"] == 3
    assert old["issues"][0]["code"] == "SUBMISSION_UNKNOWN"
    assert "保留占用" in old["narrative"] and "尚未最终结算" in old["narrative"]
    assert old["costs"]["estimated_cny"] is None and old["costs"]["partial"]
    with db.tx() as con:
        con.execute("UPDATE mcp_operations SET state='failed' WHERE kind='mix'")
        con.execute("UPDATE mcp_tasks SET state='failed',updated=190")
        con.execute("UPDATE mcp_issues SET state='resolved'")
        con.execute("UPDATE mcp_batches SET revision=revision+1,updated=190")
        con.execute("UPDATE attempts SET state='rejected',finished=189")
    new = report.publish_report(db, ref, 200)
    assert new["revision"] > old["revision"] and new["state"] == "failed"
    assert new["paths"] != old["paths"] and len(posts) == 1
    assert json.loads(Path(old["paths"][0]).read_text("utf-8")) == old


def test_scope_in_mixed_batch_and_revision_race(tmp_path, monkeypatch):
    from workbench.batch_commands import accept
    from workbench.batch_plan import preview
    from workbench.tests.test_batch_plan import source

    c, manifest = source(tmp_path, [("short", 1, 1), ("long", 1, 3)])
    plan = preview(c, dict(manifest_id=manifest["manifest_id"],
                           defaults=dict(highlights=dict(variants=[]))), 100)
    db = c.db
    ref = accept(c, "start_batch", dict(plan_id=plan["plan_id"], request_id="mix"), 101)["batch_id"]
    with db.tx() as con:
        skipped = con.execute("SELECT id FROM mcp_tasks WHERE state='skipped'").fetchone()[0]
        con.execute("UPDATE mcp_tasks SET state='completed',updated=150 WHERE state='queued'")
    one = report.get_report(db, dict(scope=dict(task_id=skipped), detail="series"))
    assert len(one["items"]) == 1 and one["state"] == "skipped"
    assert one["items"][0]["reasons"] == ["MIX_REQUIRES_TWO_EPISODES"]
    with monkeypatch.context() as patch:
        original = report._write

        def changed(path, text):
            original(path, text)
            if path.name == "summary.txt":
                with db.tx() as con:
                    con.execute("UPDATE mcp_batches SET revision=revision+1")

        patch.setattr(report, "_write", changed)
        with pytest.raises(StoreError, match="REVISION_CONFLICT"):
            report.publish_report(db, ref, 155)
    assert not list((db.root / "output").rglob("report.json"))
    saved = report.publish_report(db, ref, 160)
    assert saved["state"] == "partial" and saved["summary"]["skipped"] == 1
    assert saved["summary"]["total"] == 2 and saved["summary"]["elapsed_ms"] == 49000
    with pytest.raises(StoreError, match="NOT_FOUND"):
        report.get_report(db, dict(scope=dict(task_id=ref)))


def test_ready_then_start_has_no_cost_or_queue_during_manual_wait(tmp_path):
    from workbench.batch_commands import accept
    from workbench.batch_import import import_step
    from workbench.manifest import scan

    c, _ = setup(tmp_path)
    db, root = c.db, tmp_path / "input"
    manifest = scan(db, root, (root,), 100)
    args = dict(manifest_id=manifest["manifest_id"], series_id=manifest["summary"]["groups"][0]["series_id"],
                request_id="draft")
    item = accept(c, "import_series", args, 101)
    task = item["task_id"]
    for i in range(16):
        assert import_step(c, task, (root,), 102 + i)
    ready = report.publish_report(db, item["batch_id"], 120)
    assert ready["state"] == "ready" and ready["costs"]["estimated_cny"] == "0"
    assert ready["series"][0]["timing"]["import_ms"] == 15000
    with db.tx(False) as con:
        digest = con.execute("SELECT fingerprint FROM mcp_tasks WHERE id=?", (task,)).fetchone()[0]
    accept(c, "start_series", dict(task_id=task, fingerprint=digest, request_id="start"), 300)
    queued = report.summarize(db, dict(task_id=task), 303)
    assert queued["series"][0]["timing"]["queue_ms"] == 4000
    assert not queued["paths"] and not queued["final"] and queued["summary"]["elapsed_ms"] == 202000
    assert Path(ready["paths"][0]).is_file()


@pytest.mark.parametrize("verified,failed,state", [(1, 2, "partial"), (0, 39, "failed"), (1, 0, "completed")])
def test_all_mix_gap_is_relative_to_candidates(tmp_path, verified, failed, state):
    c, make = setup(tmp_path)
    task = make(None, highlights=dict(variants=[]))
    posts = []
    replies = engine(c, posts)
    assert dispatch_step(c, task, 120)
    c.step(130)
    op = reserve(c, task, 131)[0]
    jobs = replies["/batches/" + op["origin"]["batch"]]["jobs"]
    if verified:
        films(c, op, jobs[:verified])
    for job in jobs[verified:verified + failed]:
        job["status"] = "processing_failed"
    c.step(150)
    assert verify_outputs(c, task, 151)["state"] == state
    saved = report.publish_report(c.db, batch(c.db, task), 152)
    mix = saved["series"][0]["variants"]["mix"]
    assert mix["requested"] is None and mix["executable"] == 39
    assert mix["shortfall"] == 39 - verified
    assert mix["shortfall_basis"] == "executable"
    empty = 39 - verified - failed
    assert mix["no_suitable_clip"] == empty and mix["production_failed"] == failed
    assert saved["state"] == state and len(posts) == 1
    text = Path(saved["paths"][1]).read_text("utf-8")
    assert f"与可执行组合数相差 {39 - verified}" in text
    assert f"无合适片段 {empty}" in text and f"制作失败 {failed}" in text
    assert "不保证" in text and "缺口 0" not in text
