import json
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest

from workbench.batch_claims import reserve
from workbench.batch_commands import accept
from workbench.batch_dispatch import dispatch_step
from workbench.batch_import import import_step
from workbench.batch_outputs import list_outputs, recommend_outputs, verify_outputs
from workbench.batch_plan import preview
from workbench.batch_recovery import recover_issue
from workbench.batch_store import StoreError
from workbench.intake import checksum
from workbench.library import Library
from workbench.manifest import scan
from workbench.output import reserve as reserve_name
from workbench.selection import recommend
from workbench.tests.test_batch_claims import setup
from workbench.tests.test_batch_dispatch import engine
from workbench.tests.test_batch_plan import source


def films(c, op, jobs):
    db, batch = c.db, op["origin"]["batch"]
    eps = db.view(op["desk_task"])["plan"]["episodes"]
    folder = db.root / "auto/data"
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    with sqlite3.connect(folder / "jobs.sqlite3") as con:
        con.execute("CREATE TABLE IF NOT EXISTS jobs(job_id,batch_id,status,manifest_json,bundle_hash)")
        con.execute("CREATE TABLE IF NOT EXISTS checkpoints(job_id,stage,item_key,payload)")
        for n, j in enumerate(jobs):
            job = j["job_id"]
            j.update(status="succeeded", download_url=f"/jobs/{job}/artifacts/clip.mp4")
            path = reserve_name(db.root, "a", batch, job, "enhanced", 0, lambda _: job + ".mp4")
            path.write_bytes(job.encode())
            paths.append(path)
            digest = checksum(path)
            info = dict(name="clip.mp4", sha256=digest, path=str(path), size_bytes=len(job))
            con.execute("INSERT INTO jobs VALUES(?,?,'succeeded',?,'bundle')",
                        (job, None if job == batch else batch, json.dumps(dict(files=[info]))))
            if n == 2:  # successful native export with unavailable scoring evidence
                continue
            ep = next(e for e in eps if e["episode_index"] == j["first_episode"])
            start = 0 if n == 73 else n * 1000  # 1–2 and 1–4 overlap despite distant positions
            segment = dict(episode_index=ep["episode_index"], source_hash=ep["sha256"],
                           source_start_ms=start, source_end_ms=start+900, output_start_ms=0)
            story = {} if n == 73 else dict(opening=True, payoff=n == 0)
            plan = dict(bundle_hash="bundle", render_map=dict(segments=[segment]), story=story)
            checks = [dict(name=k, verdict="pass") for k in
                      "video_duration video_map audio_present audio_duration audio_map av_sync".split()]
            value = dict(sha256=digest, plan=plan, report=dict(checks=checks, verdict="pass"),
                         summary=dict(event_review="unknown"))
            con.execute("INSERT INTO checkpoints VALUES(?,'enhanced','delivery',?)",
                        (job, json.dumps(dict(value=value))))
    return paths


def test_global_ranking_across_pages(tmp_path):
    c, _ = source(tmp_path, [("show", 1, 38)])
    c.bindings = dict(a="gpu-a", b="gpu-b")
    db = c.db
    c.library = Library(db, lambda *_: 12, "test")
    root = tmp_path / "input"
    for p in root.rglob("*.mp4"):
        p.write_bytes(b"0000ftyp" + p.name.encode())
    manifest = scan(db, root, (root,), 100)
    defaults = dict(mix=dict(mode="select_n", count=10), highlights=dict(variants=[]))
    plan = preview(c, dict(manifest_id=manifest["manifest_id"], defaults=defaults), 100)
    batch = accept(c, "start_batch", dict(plan_id=plan["plan_id"], request_id="test"), 101)
    with db.tx(False) as con:
        task = con.execute("SELECT id FROM mcp_tasks").fetchone()[0]
    for n in range(39):
        assert import_step(c, task, (root,), 102+n)
    posts = []
    replies = engine(c, posts)
    assert dispatch_step(c, task, 150)
    c.step(160)
    op = reserve(c, task, 162)[0]
    jobs = replies["/batches/" + op["origin"]["batch"]]["jobs"]
    paths = films(c, op, jobs)
    paths[1].write_bytes(b"bad")
    db.record(op["desk_task"], "review_mark", id=op["attempt_id"], job=jobs[3]["job_id"],
              label="4–5", variant="enhanced")
    c.step(180)
    assert verify_outputs(c, task, 190)["state"] == "partial"
    scope = dict(task_id=task)
    selected = list_outputs(db, dict(scope=scope, selected_only=True))
    assert len(selected["items"]) == 10
    assert all(Path(item["path"]).is_file() and item["selected"] for item in selected["items"])
    assert len(list(paths[0].parent.glob("*.mp4"))) == 108
    assert not list_outputs(db, dict(scope=scope, variant="highlight"))["items"]
    args = dict(task_id=task, variant="mix", count=110, limit=100)
    before = db.file.read_bytes()
    first = recommend_outputs(db, args)
    second = recommend_outputs(db, dict(args, cursor=first["next_cursor"]))
    assert first["shortfall"] == second["shortfall"] == 6
    assert len(first["items"]) == 100 and len(second["items"]) == 8
    excluded = {r["reason"]: r for r in second["items"] if not r["recommended"]}
    assert excluded["时间线相近"]["similar"] == first["items"][0]["output_id"]
    assert set(excluded) == {"时间线相近", "DELIVERY_MISSING", "NO_EVIDENCE", "REVIEW_MARK"}
    assert recommend_outputs(db, dict(args, variant="highlight"))["shortfall"] == 110
    assert db.file.read_bytes() == before and len(posts) == 1
    with db.tx() as con:
        con.execute("INSERT OR REPLACE INTO retention VALUES(?,190,191,192)", (op["desk_task"],))
    with pytest.raises(StoreError, match="ANALYSIS_EXPIRED"):
        recommend_outputs(db, args)
    assert list_outputs(db, dict(scope=dict(batch_id=batch["batch_id"]), selected_only=True)) == selected
    with pytest.raises(ValueError):
        recommend([], 101)


def high_films(c, op, reply):
    from hashlib import sha256

    from workbench.prefix import OPENING_MS
    reply.setdefault("timings", {})["prefix_guard_ms"] = OPENING_MS
    job = reply["job_id"]
    outputs = {}
    home = c.db.root
    folder = home / "highlight/jobs"
    folder.mkdir(parents=True)
    paths = {}
    with sqlite3.connect(folder / "jobs.sqlite3") as con:
        con.execute("CREATE TABLE episodes(id,batch_id)")
        con.execute("CREATE TABLE checkpoints(job_id,stage,payload)")
        con.execute("INSERT INTO episodes VALUES(?,?)", (job, reply["id"]))
        layout = dict(ends=[20000*n for n in range(1, 16)], tracks=[dict(number=1, start=0, end=20000)])
        digest = sha256(json.dumps(layout, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        ctx = dict(inputs=[], layout=digest)
        pick = dict(start_ms=16000, end_ms=16900, quality_score=91)
        for stage, data in (("merge", layout), ("decision", dict(highlights=[pick]))):
            record = dict(state="ready", context=ctx, data=data)
            con.execute("INSERT INTO checkpoints VALUES(?,?,?)", (job, stage, json.dumps(record)))
        for v in reply["variants"]:
            path = reserve_name(home, "b", op["origin"]["batch"], job, v, 1, lambda _: v + ".mp4")
            path.write_bytes(v.encode())
            paths[v] = path
            record = dict(state="ready", path=str(path), size_bytes=len(v), sha256=checksum(path))
            con.execute("INSERT INTO checkpoints VALUES(?,?,?)", (job, f"export/1/{v}", json.dumps(record)))
            outputs[v] = dict(state="ready", download_path=f"/episodes/{job}/outputs/1/{v}")
    reply["highlights"] = [dict(rank=1, outputs=outputs)]
    return paths


def task_data(db, task):
    with db.tx(False) as con:
        return json.loads(con.execute("SELECT payload FROM mcp_tasks WHERE id=?", (task,)).fetchone()[0])


def test_follow_then_reuse_and_recheck(tmp_path):
    c, make = setup(tmp_path)
    db = c.db
    high = dict(target=dict(mode="fixed", count=1))
    task, sub = [make(1, highlights=high) for _ in range(2)]
    posts = []
    replies = engine(c, posts)
    for t in (task, sub):
        assert dispatch_step(c, t, 120)
    assert verify_outputs(c, sub, 121) == dict(changed=False, state="verifying")
    c.step(130)
    first, _ = reserve(c, task, 131)
    job = first["origin"]["batch"]
    films(c, first, [dict(job_id=job, first_episode=first["unit"]["first"])])
    c.step(150)
    assert verify_outputs(c, task, 151) == dict(changed=True, state="running")
    assert not verify_outputs(c, task, 152)["changed"]
    assert len(list_outputs(db, dict(scope=dict(task_id=task)))["items"]) == 1
    assert verify_outputs(c, sub, 152) == dict(changed=True, state="verifying")
    _, last = reserve(c, task, 153)
    paths = high_films(c, last, replies["/batches/" + last["origin"]["batch"]])
    paths["prefixed"].write_bytes(b"broken")
    c.step(170)
    assert verify_outputs(c, task, 171)["state"] == "partial"
    before = list_outputs(db, dict(scope=dict(task_id=task)))["items"]
    assert len(before) == 3 and sum(r["verified"] for r in before) == 2
    assert task_data(db, task)["delivery"]["shortfall"] == dict(mix=0, highlight=0, prefixed=1)
    with db.tx(False) as con:
        issue, = con.execute("SELECT * FROM mcp_issues WHERE code='DELIVERY_MISSING' AND state='open'")
        assert json.loads(issue["payload"])["actions"] == ["recheck_delivery"]
    paths["prefixed"].write_bytes(b"prefixed")
    args = dict(request_id=str(uuid4()), action="recheck_delivery", issue_id=issue["id"],
                expected_revision=issue["revision"])
    recover_issue(c, args, 175)
    assert verify_outputs(c, task, 176)["state"] == "completed"
    assert not verify_outputs(c, task, 177)["changed"]
    assert verify_outputs(c, sub, 178)["state"] == "completed"
    other = make(1, highlights=high)
    assert dispatch_step(c, other, 179)
    assert verify_outputs(c, other, 180)["state"] == "completed"
    for t, action in [(task, "produce"), (sub, "follow"), (other, "reuse")]:
        items = list_outputs(db, dict(scope=dict(task_id=t)))["items"]
        assert len(items) == 3 and all(r["action"] == action and r["verified"] for r in items)
        assert task_data(db, t)["delivery"]["reused"] == (0 if t == task else 3)
        assert not list_outputs(db, dict(scope=dict(task_id=t), selected_only=True))["items"]
        if t == task:
            assert [r["output_id"] for r in before] == [r["output_id"] for r in items]
        else:
            assert all(op["origin"]["historical_cost"] for op in reserve(c, t, 180))
        for v in ("mix", "highlight", "prefixed"):
            result = recommend_outputs(db, dict(task_id=t, variant=v, count=1))
            assert len(result["items"]) == 1 and result["shortfall"] == 0
    paths["highlight"].write_bytes(b"bad")
    assert recommend_outputs(db, dict(task_id=sub, variant="highlight", count=1))["shortfall"] == 1
    assert len(posts) == 2


def test_all_distinguishes_empty_from_failure(tmp_path):
    c, make = setup(tmp_path)
    task = make(None, highlights=dict(variants=[]))
    posts = []
    replies = engine(c, posts)
    dispatch_step(c, task, 120)
    c.step(130)
    op = reserve(c, task, 131)[0]
    jobs = replies["/batches/" + op["origin"]["batch"]]["jobs"]
    films(c, op, jobs[:1])
    c.step(150)
    assert verify_outputs(c, task, 151)["state"] == "completed"
    summary = task_data(c.db, task)["delivery"]
    assert summary["empty"] == 38 and summary["verified"] == 1 and summary["shortfall"]["mix"] == 0
    assert all(not op["work_key"] for op in reserve(c, task, 152))


def test_partial_overlap_rechecks_pinned_history(tmp_path):
    c, make = setup(tmp_path)
    posts = []
    engine(c, posts)
    one = make(1, highlights=dict(variants=[]))
    dispatch_step(c, one, 120)
    c.step(130)
    first, = reserve(c, one, 131)
    path, = films(c, first, [dict(job_id=first["origin"]["batch"], first_episode=first["unit"]["first"])])
    c.step(150)
    assert verify_outputs(c, one, 151)["state"] == "completed"
    two = make(2, highlights=dict(variants=[]))
    dispatch_step(c, two, 155)
    assert verify_outputs(c, two, 156) == dict(state="running", changed=True)
    c.step(160)
    reused, new = reserve(c, two, 161)
    assert reused["action"] == "reuse"
    films(c, new, [dict(job_id=new["origin"]["batch"], first_episode=new["unit"]["first"])])
    c.step(180)
    assert verify_outputs(c, two, 181)["state"] == "completed"
    assert task_data(c.db, two)["delivery"]["verified"] == 2
    another = make(2, highlights=dict(variants=[]))
    dispatch_step(c, another, 190)
    path.write_bytes(b"bad")
    assert verify_outputs(c, another, 191)["state"] == "partial"
    assert task_data(c.db, another)["delivery"]["verified"] == 1
    assert len(posts) == 2


def test_rejected_producer_settles_subscriber(tmp_path):
    from workbench.batch_recovery import recovery_step

    c, make = setup(tmp_path)
    task, sub = [make(1, highlights=dict(variants=[])) for _ in range(2)]
    for t in (task, sub):
        assert dispatch_step(c, t, 120)
    op, = reserve(c, task, 121)
    c.db.update(op["attempt_id"], "rejected")
    recovery_step(c, 122)
    for t in (task, sub):
        assert verify_outputs(c, t, 123)["state"] == "failed"
        assert not list_outputs(c.db, dict(scope=dict(task_id=t)))["items"]
    assert reserve(c, task, 124)[0]["work_key"]


@pytest.mark.parametrize("device,preview", [("cpu", True), ("cpu", False), ("gpu", False)])
def test_web_history_or_subscription(tmp_path, device, preview):
    from types import SimpleNamespace

    from workbench.batch_claims import homes
    from workbench.batch_dispatch import combo_plan
    from workbench.batch_plan import windows
    from workbench.batch_recovery import recovery_step
    from workbench.batch_report import publish_report
    from workbench.batch_view import project
    from workbench.contracts import normalize, options
    from workbench.delivery import verified
    from workbench.ledger import Ledger
    from workbench.output import output_root

    c, make = setup(tmp_path)
    task = make(1, highlights=dict(variants=[]))
    with c.db.tx(False) as con:
        master = con.execute("SELECT desk_task FROM mcp_links WHERE task_id=?", (task,)).fetchone()[0]
    db = c.db if device == c.device else Ledger(homes(c)[device])
    first, last = windows(1, 15, 1)[0]
    plan = combo_plan(c.db.view(master)["plan"], first, last)
    plan["title"] = "web"
    key = db.add(plan)
    db.seal(key, plan)
    choice = options(plan, True, False, 0, [])
    db.confirm(key, plan["fingerprint"], choice, {"a": device + "-a"})
    aid = db.view(key)["latest"][0]["id"]
    db.update(aid, "active", batch="webjob")
    if db is c.db:
        dispatch_step(c, task, 120)
        assert not verify_outputs(c, task, 121)["changed"]
        db.update(aid, "paused")
        recovery_step(c, 122)
        with db.tx(False) as con:
            ref = con.execute("SELECT batch_id FROM mcp_tasks WHERE id=?", (task,)).fetchone()[0]
        assert verify_outputs(c, task, 123)["state"] == "blocked"
        publish_report(db, ref, 124)
        current = project(db, ref, 125)
        assert current["settled"] and current["state"] == "blocked"
        db.update(aid, "active")
        recovery_step(c, 126)
        assert not project(db, ref, 127)["settled"]
    jobs = [dict(job_id="webjob", first_episode=first, last_episode=last)]
    op = dict(desk_task=key, origin=dict(batch="webjob"))
    films(SimpleNamespace(db=db), op, jobs)
    raw = dict(batch_id="webjob", pipeline="enhanced-1", editing_strategy="enhanced", total=1,
               first_episode=first, last_episode=last, status="succeeded", jobs=jobs)
    live = normalize("a", "webjob", raw, plan, choice)
    db.update(aid, "done", live=live)
    if db is not c.db:
        if preview:
            verified(db, output_root(db.root), db.view(key), db.view(key)["latest"][0], live["items"][0])
        before = db.file.read_bytes()
        dispatch_step(c, task, 130)
    assert verify_outputs(c, task, 135)["state"] == "completed"
    row, = list_outputs(c.db, dict(scope=dict(task_id=task)))["items"]
    assert row["device"] == device and row["source"] == "web"
    assert row["action"] == ("follow" if db is c.db else "reuse")
    assert recommend_outputs(c.db, dict(task_id=task, variant="mix", count=1))["shortfall"] == 0
    if db is not c.db:
        assert db.file.read_bytes() == before
        from workbench.batch_history import find_work

        origin = dict(plan, device=c.device, bindings=c.bindings)
        unit = dict(kind="mix", first=first, last=last)
        path = Path(row["path"])
        path.write_bytes(b"123456")
        assert find_work(homes(c), origin, unit)["action"] == "conflict"
        path.write_bytes(b"webjob")
        with db.tx() as con:
            if preview:
                con.execute("UPDATE files SET sha256='bad'")
            else:
                con.execute("DELETE FROM output_names")
        assert find_work(homes(c), origin, unit)["action"] == "conflict"


@pytest.mark.parametrize("restored", [False, True])
def test_partial_delivery_rechecked_at_settlement(tmp_path, restored):
    from workbench.contracts import normalize

    c, make = setup(tmp_path)
    db = c.db
    task = make(1, highlights=dict(target=dict(mode="fixed", count=1)))
    assert dispatch_step(c, task, 120)
    mix, high = reserve(c, task, 121)
    db.update(high["attempt_id"], "active", batch="high")
    high = reserve(c, task, 122)[1]
    child = db.view(high["desk_task"])
    reply = dict(id="high", job_id="high", state="completed", first_index=1, highlight_count=1,
                 variants=["highlight", "prefixed"], sources=[e["name"] for e in child["plan"]["episodes"]])
    paths = high_films(c, high, reply)
    paths["prefixed"].write_bytes(b"broken")
    db.update(high["attempt_id"], "done", live=normalize("b", "high", reply, child["plan"], child["choice"]))
    assert verify_outputs(c, task, 130) == dict(changed=True, state="running")
    assert reserve(c, task, 131)[1]["state"] == "partial"
    if restored:
        paths["prefixed"].write_bytes(b"prefixed")
    else:
        paths["highlight"].unlink()
    db.update(mix["attempt_id"], "active", batch="mix")
    mix = reserve(c, task, 135)[0]
    child = db.view(mix["desk_task"])
    first, last = mix["unit"]["first"], mix["unit"]["last"]
    jobs = [dict(job_id="mix", first_episode=first, last_episode=last)]
    films(c, mix, jobs)
    reply = dict(batch_id="mix", pipeline="enhanced-1", editing_strategy="enhanced", total=1,
                 first_episode=first, last_episode=last, status="succeeded", jobs=jobs)
    db.update(mix["attempt_id"], "done", live=normalize("a", "mix", reply, child["plan"], child["choice"]))
    assert verify_outputs(c, task, 140)["state"] == ("completed" if restored else "partial")
    assert task_data(db, task)["delivery"]["verified"] == (3 if restored else 1)
    rows = list_outputs(db, dict(scope=dict(task_id=task)))["items"]
    assert sum(row["verified"] for row in rows) == (3 if restored else 1)
    assert reserve(c, task, 141)[1]["state"] == ("completed" if restored else "failed")
    with db.tx(False) as con:
        issue, = con.execute("SELECT * FROM mcp_issues WHERE code='DELIVERY_MISSING'")
        assert issue["state"] == ("resolved" if restored else "open")
        assert json.loads(issue["payload"])["actions"] == ([] if restored else ["recheck_delivery"])
