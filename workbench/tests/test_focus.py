import httpx
import pytest

from workbench.contracts import options
from workbench.control import Coordinator, ordered
from workbench.intake import Gate, checksum, draft, stamp
from workbench.ledger import Ledger
from workbench.tests.test_control import ok


def setup_focus(root, side, route):
    db = Ledger(root)
    plan = draft("剧", 3, [f"ep{i}.mp4" for i in range(3, 7)])
    plan["focus"] = dict(side=side, label="3–6" if side == "a" else "2",
                         variant="enhanced" if side == "a" else "prefixed", binding=side)
    key = db.add(plan)
    for e in plan["episodes"]:
        f = db.sources / key / (str(e["episode_index"]) + ".media")
        f.write_bytes(bytes([e["episode_index"]]) * 15)
        e.update(sha256=checksum(f), size=15)
    plan.update(fingerprint=stamp(plan["episodes"]), bytes=60)
    db.seal(key, plan)
    cfg = options(plan, side == "a", side == "b", 1, [] if side == "a" else ["prefixed"])
    assert cfg["max_files"] == 1
    db.confirm(key, plan["fingerprint"], cfg, {side:side})
    client = httpx.Client(base_url="http://" + side, transport=httpx.MockTransport(route))
    return Coordinator(db, {side:client}, {side:side}, lambda *_: None), key, plan


def test_only_one_job_even_for_four_episodes(tmp_path):
    posts = []
    def route(req):
        if req.method == "POST":
            posts.append(req.url.path)
            assert req.read().count(b'name="files"') == 4
            return httpx.Response(202, json={"job_id":"single"})
        if req.url.path == "/jobs/single":
            return httpx.Response(200, json=dict(
                job_id="single", batch_id=None, bundle_hash=bundle,
                pipeline="enhanced-1", editing_strategy="enhanced",
                status="succeeded", artifacts=["clip.mp4"]))
        return ok(req)

    c, key, plan = setup_focus(tmp_path, "a", route)
    bundle = stamp(ordered(plan))
    c.step(0)
    c.step(5)
    a, = c.db.view(key)["latest"]
    assert posts == ["/jobs"] and a["state"] == "done"
    assert a["live"]["ready"] == a["live"]["total"] == 1
    assert a["live"]["items"][0]["label"] == "3–6"
    plan["episodes"][0]["sha256"] = "x"
    with pytest.raises(Gate):
        c.inspect(dict(plan=plan,choice={}), a, "single")


def test_local_render_cannot_expand_or_submit_after_restart(tmp_path):
    c, key, plan = setup_focus(tmp_path, "b", ok)
    for args in [(True,True,1,["prefixed"]), (False,True,2,["prefixed"]),
                 (False,True,1,["highlight"])]:
        with pytest.raises(Gate):
            options(plan, *args)
    a, = c.db.view(key)["latest"]
    assert c.db.claim(a["id"])
    c.db.recover()
    c.step(0)
    assert c.db.view(key)["latest"][0]["state"] == "rejected"


def test_draft_needs_exact_identity_and_explicit_scope(tmp_path):
    from fastapi.testclient import TestClient
    from workbench.library import Library
    from workbench.web import create
    from .test_library import seed

    db = Ledger(tmp_path)
    c = Coordinator(db, {}, {"a":"a"}, lambda *_:None)
    c.library = Library(db, lambda *_:10, "edition")
    key = seed(db, c.library)
    p = db.view(key)["plan"]
    db.confirm(key, p["fingerprint"], options(p, True, False, 1, []), c.bindings)
    aid = db.view(key)["latest"][0]["id"]
    identity = dict(job="failed_job", variant="enhanced", label="1–2")
    db.update(aid, "done", batch="old", live=dict(ready=0, errors=1, items=[dict(identity, path=None)]))
    with TestClient(create(c, tmp_path/"out", 8100), base_url="http://127.0.0.1:8100",
                    headers={"x-workbench":"1"}) as client:
        url = f"/api/{key}/focus/{aid}/0"
        assert client.post(url, json=dict(identity, job="wrong")).status_code == 422
        child = client.post(url, json=identity).json()
        assert child["received"] == [1,2] and not child["attempts"]
        target = "/api/" + child["id"]
        args = dict(fingerprint=child["plan"]["fingerprint"], a=True, b=False, variants=[])
        for extra in [dict(paid=True), dict(focused=True), dict(paid=True, focused=True, b=True)]:
            assert client.post(target+"/confirm", json=args|extra).status_code == 422
        for _ in range(2):
            out = client.post(target+"/confirm", json=dict(args, paid=True, focused=True)).json()
            assert len(out["attempts"]) == 1 and out["choice"]["total"] == 1
        assert client.post(target+"/redo/a/1?paid=true").status_code == 422
        assert db.view(key)["latest"][0]["batch"] == "old"


def test_local_delivery_checks_digest_and_original_rank(tmp_path):
    from workbench.delivery import deliver
    from workbench.focus import local_path

    c, key, plan = setup_focus(tmp_path, "b", ok)
    row = c.db.view(key)
    a, = row["latest"]
    a["batch"] = "render"
    src = local_path(tmp_path, "render", key)
    src.parent.mkdir(parents=True)
    src.write_bytes(b"verified")
    item = dict(label="2", variant="prefixed", job="render", path="/local/render/clip.mp4",
                filename="local.mp4", local_sha256=checksum(src))
    def copy(**changes):
        return deliver(c.db, tmp_path/"output", row, a, dict(item, **changes))
    with pytest.raises(Gate):
        copy(label="1")
    with pytest.raises(Gate):
        copy(local_sha256="wrong")
    archive = copy()
    assert archive.read_bytes() == src.read_bytes()
    assert archive == src == tmp_path / "output/剧/高光接原片/高光2-prefixed-render.mp4"
    archive.write_bytes(b"modified")
    with pytest.raises(Gate):
        copy()


def test_render_rechecks_decision_before_starting(tmp_path, monkeypatch):
    from workbench import focus

    c, key, _ = setup_focus(tmp_path, "b", ok)
    row = c.db.view(key)
    row["plan"]["focus"]["proof"] = "old"
    monkeypatch.setattr(focus, "decision", lambda *_: ("changed", {}, {}))
    with pytest.raises(Gate):
        focus.render(c.db, row)
    assert not (tmp_path/"output").exists()
