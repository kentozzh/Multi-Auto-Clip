import json
import re
import sqlite3
from types import SimpleNamespace

import httpx
import pytest

from workbench.batch_claims import reserve
from workbench.batch_dispatch import dispatch_step
from workbench.control import ordered
from workbench.delivery import verified
from workbench.intake import Gate, checksum, stamp
from workbench.ledger import Ledger
from workbench.output import output_root, reserve as reserve_name
from workbench.tests.test_batch_claims import setup
from workbench.tests.test_control import ok


def engine(c, posts):
    replies = {}

    def route(req):
        side, path = req.url.host, req.url.path
        if path == "/internal/ready":
            return httpx.Response(200, json=dict(binding="gpu-" + side, ready=True))
        if path in ("/jobs", "/batches"):
            with c.db.tx(False) as con:
                aid, key = con.execute(
                    "SELECT id,task FROM attempts WHERE state='sending' AND side=?", (side,)
                ).fetchone()
                assert con.execute("""SELECT 1 FROM mcp_operations WHERE state='sending'
                    AND json_extract(payload,'$.attempt_id')=?""", (aid,)).fetchone()
            row = c.db.view(key)
            plan, choice = row["plan"], row["choice"]
            files = req.read()
            assert b'name="force"\r\n\r\nfalse' in files
            ids = [e["episode_index"] for e in plan["episodes"]]
            assert files.count(b'name="files"') == len(ids)
            assert all(f"0000ftypep{i}.mp4".encode() in files for i in ids)
            posts.append((side, path, tuple(ids)))
            job = f"job{aid}"
            if side == "a":
                assert b'name="strategy_version"\r\n\r\nenhanced-1' in files
                meta = json.loads(re.search(rb'name="metadata"\r\n\r\n([^\r]+)', files)[1])
                assert [e["episode_index"] for e in meta["episodes"]] == ids
                a = dict(pipeline="enhanced-1", editing_strategy="enhanced", status="succeeded")
                if path == "/jobs":
                    replies[path + "/" + job] = dict(
                        a, job_id=job, batch_id=None, bundle_hash=stamp(ordered(plan)), artifacts=["clip.mp4"])
                    return httpx.Response(202, json=dict(job_id=job))
                jobs = [dict(job_id=f"{job}_{i}_{w}", first_episode=i, last_episode=i+w-1,
                             status="no_suitable_clip") for w in (2, 3, 4) for i in ids if i+w-1 in ids]
                replies[path + "/" + job] = dict(
                    a, batch_id=job, total=len(jobs), first_episode=ids[0], last_episode=ids[-1], jobs=jobs)
            else:
                assert files.count(b'name="variants"') == 2
                replies[path + "/" + job] = dict(
                    id=job, job_id=job, state="completed", first_index=ids[0], highlights=[],
                    highlight_count=choice["target"], variants=choice["variants"],
                    sources=[e["name"] for e in plan["episodes"]])
            return httpx.Response(202, json=dict(batch_id=job, id=job, total=choice["total"]))
        if path in replies:
            return httpx.Response(200, json=replies[path])
        return ok(req)

    c.clients = {s: httpx.Client(base_url="http://" + s, transport=httpx.MockTransport(route)) for s in "ab"}
    c.admit = lambda *_: None
    return replies


@pytest.mark.parametrize("count", [10, None])
def test_native_endpoint_counts(tmp_path, count):
    c, make = setup(tmp_path)
    task = make(count)
    posts = []
    engine(c, posts)
    c.admit = lambda *_: "low"
    dispatch_step(c, task, 120)
    c.step(120)
    assert not posts
    c.admit = lambda *_: None
    for i in range(14):
        now = 140 + i*20
        dispatch_step(c, task, now)
        c.step(now)
    a = [(path, ids) for s, path, ids in posts if s == "a"]
    assert len(a) == (count or 1)
    assert [(path, ids) for s, path, ids in posts if s == "b"] == [("/batches", tuple(range(1, 16)))]
    if count:
        assert len(set(a)) == 10 and all(
            path == "/jobs" and 2 <= len(ids) <= 4 for path, ids in a)
    else:
        assert a == [("/batches", tuple(range(1, 16)))]
    ops = reserve(c, task, now)
    assert len(ops) == (count or 39) + 1
    assert all(op["state"] == "verifying" and op["origin"]["batch"] for op in ops)
    assert len({op["desk_task"] for op in ops}) == (11 if count else 1)
    assert not dispatch_step(c, task, now)


def test_overlap_sends_only_missing_units(tmp_path):
    c, make = setup(tmp_path)
    tasks = [make(10), make(None), make(2)]
    posts = []
    engine(c, posts)
    for task in tasks:
        assert dispatch_step(c, task, 120)
    full, sub = [reserve(c, t, 125) for t in tasks[1:]]
    assert sum("attempt_id" in op for op in full) == 29
    assert all(op["state"] == "subscribed" and "attempt_id" not in op for op in sub)
    for n in range(42):
        c.step(130 + 5*n)
    assert len(posts) == 40
    assert len(set(ids for _, path, ids in posts if path == "/jobs")) == 39
    assert sum(side == "b" for side, _, _ in posts) == 1


def test_range_references_and_quota(tmp_path):
    c, make = setup(tmp_path)
    task = make(None, highlights=dict(range=dict(first=6, last=11)))
    posts = []
    engine(c, posts)
    c.multi = True
    c.quota = SimpleNamespace(healthy=lambda: False)
    assert dispatch_step(c, task, 120)
    c.step(125)
    assert not posts
    c.quota = SimpleNamespace(healthy=lambda: True)
    c.step(155)
    assert posts == [("a", "/batches", tuple(range(1, 16)))]
    c.step(180)
    assert posts[1:] == [("b", "/batches", tuple(range(6, 12)))]
    with c.db.tx(False) as con:
        links = dict(con.execute("SELECT kind,desk_task FROM mcp_links WHERE task_id=?", (task,)).fetchall())
    assert set(links) == {"master", "mix", "highlights"}
    for kind in ("mix", "highlights"):
        child = c.db.view(links[kind])
        assert child["plan"]["managed"]["master_id"] == links["master"]
        assert not (c.db.sources / links[kind]).exists()


def test_restart_and_job_identity(tmp_path):
    c, make = setup(tmp_path)
    task = make(2)
    posts = []
    replies = engine(c, posts)
    c.multi = True
    c.quota = SimpleNamespace(healthy=lambda: True)
    assert dispatch_step(c, task, 120)
    c.step(125)
    assert len(posts) == 1
    first, second, _ = reserve(c, task, 126)
    row = c.db.view(first["desk_task"])
    assert not row["plan"].get("focus") and row["choice"]["total"] == 1
    reply = replies["/jobs/" + first["origin"]["batch"]]
    reply["bundle_hash"] = "wrong"
    c.db = Ledger(c.db.root)
    c.db.recover()
    c.step(150)
    assert c.db.view(row["id"])["latest"][0]["state"] == "isolated"
    assert reserve(c, task, 156)[0]["state"] == "unknown"
    assert not dispatch_step(c, task, 160)
    c.step(200)
    assert len(posts) == 1
    assert c.db.view(second["desk_task"])["latest"][0]["state"] == "waiting"


def test_restart_sending_and_atomic_registration(tmp_path, monkeypatch):
    c, make = setup(tmp_path)
    task = make(3)
    posts = []
    engine(c, posts)
    original = c.db.confirm_in

    def crash(*args):
        original(*args)
        raise SystemExit

    with monkeypatch.context() as mp:
        mp.setattr(c.db, "confirm_in", crash)
        with pytest.raises(SystemExit):
            dispatch_step(c, task, 123)
    assert not c.db.schedule() and len(c.db.keys()) == 1
    assert dispatch_step(c, task, 125)
    op = reserve(c, task, 125)[0]
    assert c.db.claim(op["attempt_id"])
    c.db = Ledger(c.db.root)
    c.db.recover()
    c.step(140)
    assert not dispatch_step(c, task, 150)
    assert reserve(c, task, 160)[0]["state"] == "unknown" and not posts


@pytest.mark.parametrize("count", [None, 1])
def test_managed_admission_and_delivery(tmp_path, count):
    c, make = setup(tmp_path)
    c.enable_staggered()
    task = make(count)
    posts = []
    replies = engine(c, posts)
    capacities = []
    c.admit = lambda side, plan, choice: capacities.append(choice)
    assert dispatch_step(c, task, 120)
    c.step(125)
    assert len(posts) == 1
    first = reserve(c, task, 126)[0]
    if not count:
        reply = replies["/batches/" + first["origin"]["batch"]]
        reply["status"] = "running"
        item = reply["jobs"][0]
        job = item["job_id"]
        item.update(status="succeeded", download_url=f"/jobs/{job}/artifacts/clip.mp4")
    else:
        job = first["origin"]["batch"]
        c.db = Ledger(c.db.root)
        c.db.recover()
    c.step(150)
    assert len(posts) == 2 and posts[-1][0] == "b"
    if count:
        assert capacities[-1]["mode"] == "sequential" and capacities[0]["max_files"] == 1
    else:
        assert capacities[-1]["mode"] == "staggered" and capacities[-1]["max_files"] == 68
    row = c.db.view(first["desk_task"])
    a = row["latest"][0]
    dest = reserve_name(c.db.root, "a", a["batch"], job, "enhanced", 0, lambda title: title + ".mp4")
    dest.write_bytes(b"film")
    folder = c.db.root / "auto" / "data"
    folder.mkdir(parents=True)
    with sqlite3.connect(folder / "jobs.sqlite3") as con:
        con.execute("CREATE TABLE jobs(job_id,batch_id,status,manifest_json)")
        manifest = dict(files=[dict(name="clip.mp4", path=str(dest), sha256=checksum(dest), size_bytes=4)])
        con.execute("INSERT INTO jobs VALUES(?,?,'succeeded',?)",
                    (job, None if count else a["batch"], json.dumps(manifest)))
    assert verified(c.db, output_root(c.db.root), row, a, a["live"]["items"][0])[0] == dest


def test_combo_job_ownership(tmp_path):
    c, make = setup(tmp_path)
    task = make(2)
    posts = []
    engine(c, posts)
    assert dispatch_step(c, task, 120)
    c.step(130)
    first = reserve(c, task, 135)[0]
    row = c.db.view(first["desk_task"])
    attempt, = row["latest"]
    foreign = c.db.add(row["plan"])
    with c.db.tx() as con:
        con.execute("""INSERT INTO attempts(task,side,attempt,binding,state,batch)
            VALUES(?,'a',1,'gpu-a','done',?)""", (foreign, attempt["batch"]))
    with pytest.raises(Gate):
        c.inspect(row, attempt, attempt["batch"])
    c.step(140)
    assert not dispatch_step(c, task, 150)
    assert len(posts) == 1


def test_managed_receipt_before_send(tmp_path):
    c, make = setup(tmp_path)
    task = make(1)
    posts = []
    engine(c, posts)
    assert dispatch_step(c, task, 120)
    op = reserve(c, task, 125)[0]
    key = c.db.view(op["desk_task"])["plan"]["managed"]["master_id"]
    with c.db.tx() as con:
        con.execute("""DELETE FROM events WHERE task=? AND type='received'
                       AND json_extract(details,'$.index')=?""", (key, op["unit"]["first"]))
    c.step(130)
    assert not posts and reserve(c, task, 135)[0]["state"] == "blocked"
