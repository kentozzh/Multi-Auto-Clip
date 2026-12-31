import sqlite3
from hashlib import sha256

import pytest

from workbench import batch_history as history
from workbench.contracts import normalize, options
from workbench.intake import stamp
from workbench.ledger import Ledger
from workbench.output import output_root, reserve


MIX = dict(kind="mix", first=1, last=2)
BOTH = dict(kind="highlights", first=1, last=2, variants=["highlight", "prefixed"], target=5)


def sealed(name="original", length=2):
    episodes = [dict(episode_index=i, name=f"{name}{i}.mp4", sha256=stamp(i))
                for i in range(1, length + 1)]
    return dict(episodes=episodes, fingerprint=stamp(episodes), first=1, title=name, source="files")


@pytest.fixture
def homes(tmp_path):
    runtime = tmp_path / "runtime/host13/runtime"
    result = dict(cpu=runtime / "desk-v1-cpu", gpu=runtime / "desk-v1")
    Ledger(result["cpu"])
    return result


def request_plan():
    return dict(sealed("renamed"), device="cpu", bindings=dict(a="cpu-a", b="cpu-b"))


def web(home, unit=MIX, *, active=False, job="job", device="gpu", guarded=True):
    db = Ledger(home)
    plan = sealed()
    key = db.add(plan)
    db.seal(key, plan)
    mix = unit["kind"] == "mix"
    side = "a" if mix else "b"
    choice = options(plan, mix, not mix, unit.get("target", 1), unit.get("variants", []))
    db.confirm(key, plan["fingerprint"], choice, {side: device + "-" + side})
    aid = db.view(key)["attempts"][0]["id"]
    if active:
        return db, aid
    if mix:
        raw = dict(batch_id=job, pipeline="enhanced-1", editing_strategy="enhanced",
                   first_episode=1, last_episode=2, total=1, status="succeeded",
                   jobs=[dict(job_id=job, first_episode=1, last_episode=2, status="succeeded",
                              download_url=f"/jobs/{job}/artifacts/clip.mp4")])
    else:
        raw = dict(id=job, job_id=job, first_index=1, sources=[e["name"] for e in plan["episodes"]],
                   timings={"prefix_guard_ms": 15000} if guarded else {},
                   highlight_count=unit["target"], variants=unit["variants"], state="completed",
                   highlights=[dict(rank=i, outputs={
                       v: dict(state="ready", download_path=f"/episodes/{job}/outputs/{i}/{v}")
                       for v in unit["variants"]}) for i in range(1, unit["target"] + 1)])
    live = normalize(side, job, raw, plan, choice)
    db.update(aid, "done", batch=job, live=live)
    for item in live["items"]:
        rank = 0 if mix else int(item["label"])
        path = reserve(home, side, job, job, item["variant"], rank, lambda _: "same.mp4")
        data = job.encode()
        path.write_bytes(data)
        with db.tx() as con:
            con.execute("INSERT INTO files VALUES(?,?,?,?,?)",
                        (aid, item["path"], path.relative_to(path.parent.parent).as_posix(),
                         len(data), sha256(data).hexdigest()))
    return db, path


def test_cross_device_history(homes):
    plan = request_plan()
    assert history.find_work(homes, plan, MIX)["action"] == "produce"
    assert not homes["gpu"].exists()
    group = output_root(homes["cpu"]) / "original/混剪"
    group.mkdir(parents=True)
    (group / "same.mp4").write_bytes(b"unrelated")
    gpu, path = web(homes["gpu"])
    before = gpu.file.read_bytes()
    hit = history.find_work(homes, plan, MIX)
    assert hit["action"] == "reuse"
    assert hit["device"] == "gpu" and hit["source"] == "web"
    assert hit["files"][0]["path"] == str(path) and path.name == "same-job-1.mp4"
    path.write_bytes(b"bad")
    assert history.find_work(homes, plan, MIX)["action"] == "conflict"
    path.unlink()
    assert history.find_work(homes, plan, MIX)["action"] == "conflict"
    assert gpu.file.read_bytes() == before
    gpu.file.write_bytes(b"broken")
    assert history.find_work(homes, plan, MIX)["action"] == "conflict"


def test_old_unguarded_prefix_is_not_reused(homes):
    web(homes["gpu"], BOTH, guarded=False)
    assert history.find_work(homes, request_plan(), BOTH)["action"] == "produce"
    assert history.find_work(homes, request_plan(), dict(BOTH, variants=["highlight"]))["action"] == "reuse"


def test_highlight_target_and_variants(homes):
    plan = request_plan()
    db, path = web(homes["gpu"], BOTH)
    assert history.find_work(homes, plan, dict(BOTH, target=10))["action"] == "produce"
    one = dict(BOTH, variants=["highlight"])
    assert len(history.find_work(homes, plan, BOTH)["files"]) == 10
    path.unlink()
    assert history.find_work(homes, plan, BOTH)["action"] == "conflict"
    assert len(history.find_work(homes, plan, one)["files"]) == 5
    web(homes["cpu"], one, device="cpu", job="other")
    assert history.find_work(homes, plan, BOTH)["action"] == "conflict"
    assert history.find_work(homes, plan, one)["device"] == "cpu"


def test_overlap_and_binding(homes):
    plan = dict(request_plan(), **sealed(length=4))
    key = history.work_key(plan, MIX, "a")
    assert key == history.work_key(request_plan(), dict(MIX, selection_target=3), "a")
    assert key != history.work_key(plan, MIX, "b")
    assert key != history.work_key(plan, dict(MIX, rule_version="other"), "a")
    web(homes["cpu"], device="cpu", active=True)
    hits = history.find_many(homes, plan, [MIX, dict(MIX, first=2, last=3)])
    assert [r["action"] for r in hits] == ["follow", "produce"]
    assert history.find_work(homes, dict(plan, bindings={"a": "new"}), MIX)["action"] == "conflict"
    web(homes["gpu"], active=True)
    hit = history.find_work(homes, plan, MIX)
    assert hit["action"] == "conflict" and hit["device"] == "gpu"


def test_ambiguity_and_latest_complete(homes):
    plan = request_plan()
    gpu, original = web(homes["gpu"])
    _, newer = web(homes["gpu"], job="newer")
    assert history.find_work(homes, plan, MIX)["files"][0]["path"] == str(newer)
    newer.unlink()
    assert history.find_work(homes, plan, MIX)["files"][0]["path"] == str(original)
    with sqlite3.connect(homes["cpu"] / "control.sqlite3") as con:
        con.execute("INSERT INTO output_names VALUES('a','other','enhanced',0,?)",
                    (original.relative_to(output_root(homes["cpu"])).as_posix(),))
    assert history.find_work(homes, plan, MIX)["action"] == "conflict"
    with gpu.tx() as con:
        con.execute("UPDATE series SET plan=json_set(plan,'$.episodes[0].sha256','bad')")
    assert history.find_work(homes, plan, MIX)["action"] == "conflict"


def test_pending_producer_and_snapshot_change(homes):
    from json import dumps
    from uuid import uuid4

    plan = request_plan()
    before = history.find_work(homes, plan, BOTH)
    cpu = Ledger(homes["cpu"])
    with cpu.tx() as con:
        assert history.unchanged(con, homes, "cpu", before["versions"])
    db = Ledger(homes["gpu"])
    with cpu.tx() as con:
        assert not history.unchanged(con, homes, "cpu", before["versions"])
    peer = dict(plan, device="gpu", bindings={"b": "gpu-b"})
    batch, task, op = (str(uuid4()) for _ in range(3))
    payload = dumps({"history": history.claim_history(peer, BOTH)})
    with db.tx() as con:
        con.execute("INSERT INTO mcp_snapshots(id,kind,payload,created) VALUES (?,'plan','{}',0)", (batch,))
        con.execute("""INSERT INTO mcp_batches(id,snapshot_id,source,state,created,updated)
                       VALUES (?,?,'files','queued',0,0)""", (batch, batch))
        con.execute("""INSERT INTO mcp_tasks(id,batch_id,series_id,state,created,updated,payload)
                       VALUES (?,?,?,'queued',0,0,'{}')""", (task, batch, str(uuid4())))
        con.execute("""INSERT INTO mcp_operations(id,task_id,kind,state,work_key,created,updated,payload)
                       VALUES (?,?,'highlights','queued',?,0,0,?)""",
                    (op, task, history.work_key(peer, BOTH, "gpu-b"), payload))
    one = dict(BOTH, variants=["highlight"])
    hit = history.find_work(homes, plan, one)
    assert hit["action"] == "conflict" and hit["op_id"] == op
    local = history.find_work(homes, peer, one)
    assert local["action"] == "follow" and local["op_id"] == op
    with db.tx() as con:
        assert history.unchanged(con, homes, "gpu", local["versions"])
        con.execute("UPDATE mcp_operations SET state='blocked'")
        assert not history.unchanged(con, homes, "gpu", local["versions"])
    assert history.find_work(homes, peer, one)["action"] == "conflict"


def test_new_spec_and_unrelated_content(homes):
    plan = request_plan()
    web(homes["gpu"], dict(BOTH, variants=["highlight"]))
    assert history.find_work(homes, plan, BOTH)["action"] == "produce"
    one = dict(BOTH, variants=["highlight"])
    assert history.find_work(homes, plan, dict(one, rule_version="v2"))["action"] == "conflict"
    plan["episodes"][0]["sha256"] = stamp(9)
    plan["fingerprint"] = stamp(plan["episodes"])
    assert history.find_work(homes, plan, one)["action"] == "produce"


def test_concurrent_web_owners_conflict(homes):
    for _ in range(2):
        web(homes["cpu"], active=True, device="cpu")
    result = history.find_work(homes, request_plan(), MIX)
    assert result["action"] == "conflict" and result["source"] == "web"


def test_bad_live_isolated_to_candidate(homes):
    gpu, original = web(homes["gpu"])
    web(homes["gpu"], job="newer")
    with gpu.tx() as con:
        con.execute("UPDATE attempts SET live='{' WHERE batch='newer'")
    plan = dict(request_plan(), **sealed(length=3))
    units = [MIX, dict(MIX, first=2, last=3)]
    results = history.find_many(homes, plan, units)
    assert [r["action"] for r in results] == ["reuse", "produce"]
    assert results[0]["files"][0]["path"] == str(original)
    original.unlink()
    assert [r["action"] for r in history.find_many(homes, plan, units)] == ["conflict", "produce"]


def test_missing_native_manifest_isolated_to_candidate(homes):
    gpu, original = web(homes["gpu"])
    web(homes["gpu"], job="newer")
    with gpu.tx() as con:
        con.execute("DELETE FROM files WHERE attempt_id IN (SELECT id FROM attempts WHERE batch='newer')")
    plan = dict(request_plan(), **sealed(length=3))
    results = history.find_many(homes, plan, [MIX, dict(MIX, first=2, last=3)])
    assert [r["action"] for r in results] == ["reuse", "produce"]
    assert results[0]["files"][0]["path"] == str(original)
