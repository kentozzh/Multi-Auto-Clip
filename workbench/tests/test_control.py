import httpx
import pytest

from workbench.contracts import options
from workbench.control import Coordinator
from workbench.intake import checksum, draft
from workbench.ledger import Ledger


def fixture(tmp_path, handler):
    db = Ledger(tmp_path)
    plan = draft("剧", 0, ["ep0.mp4", "ep1.mp4"])
    key = db.add(plan)
    for i, e in enumerate(plan["episodes"]):
        f = db.sources / key / f"{i}.media"
        f.write_bytes(bytes([i]) * 15)
        e.update(sha256=checksum(f), size=15)
    plan.update(fingerprint="fp", bytes=30)
    db.seal(key, plan)
    choice = options(plan, True, True, 1, ["highlight", "prefixed"])
    db.confirm(key, "fp", choice, {"a": "a", "b": "b"})
    clients = {
        s: httpx.Client(base_url="http://" + s, transport=httpx.MockTransport(handler))
        for s in "ab"
    }
    c = Coordinator(db, clients, {"a": "a", "b": "b"}, lambda *_: None)
    return c, key


def ok(req):
    side = req.url.host
    if req.url.path == "/internal/ready":
        return httpx.Response(200, json={"binding": side, "ready": True})
    if req.url.path == "/api/editing-strategies":
        return httpx.Response(
            200,
            json={
                "options": [
                    {"value": "enhanced", "pipeline": "enhanced-1", "available": True}
                ]
            },
        )
    if req.url.path == "/batches":
        data = req.read()
        assert data.count(b'name="files"') == 2
        if side == "b":
            assert data.count(b'name="variants"') == 2
        return httpx.Response(202, json={"batch_id": side, "total": 1, "id": side})
    if req.url.path.startswith("/internal/check/"):
        return httpx.Response(200, json={"match": True})
    if req.url.path == "/batches/a":
        return httpx.Response(
            200,
            json={
                "batch_id": "a",
                "status": "succeeded",
                "pipeline": "enhanced-1",
                "editing_strategy": "enhanced",
                "total": 1,
                "first_episode": 0,
                "last_episode": 1,
                "jobs": [
                    {
                        "job_id": "x",
                        "first_episode": 0,
                        "last_episode": 1,
                        "status": "succeeded",
                        "download_url": "/jobs/x/artifacts/clip.mp4",
                    }
                ],
            },
        )
    if req.url.path == "/api/history":
        return httpx.Response(
            200, json={"jobs": [{"job_id": "x", "usage": {"api_calls": 2}}], "total": 1}
        )
    if req.url.path.endswith("manifest.json"):
        return httpx.Response(200, json={"files": []})
    if req.url.path == "/batches/b":
        return httpx.Response(
            200,
            json={
                "id": "b",
                "job_id": "z",
                "state": "completed",
                "first_index": 0,
                "sources": ["ep0.mp4", "ep1.mp4"],
                "highlight_count": 1,
                "variants": ["prefixed", "highlight"],
                "highlights": [
                    {
                        "rank": 1,
                        "outputs": {
                            v: {
                                "state": "ready",
                                "download_path": f"/episodes/z/outputs/1/{v}",
                            }
                            for v in ["highlight", "prefixed"]
                        },
                    }
                ],
            },
        )
    raise AssertionError(str(req.url))


def test_send_once(tmp_path):
    c, key = fixture(tmp_path, ok)
    for t in range(6):
        c.step(t * 40 + 1)
    r = c.db.view(key)
    assert r["status"] == "全部交付"
    assert [a["live"]["ready"] for a in r["latest"]] == [1, 2]
    assert len([e for e in c.db.events(key) if e["type"] == "sending"]) == 2
    transfers = [e["details"] for e in c.db.events(key) if e["type"] == "transfer"]
    assert [t["source"] for t in transfers] == ["local_a", "local_b"]
    assert all(
        t["bytes"] > 30 and not t["disconnected"] and t["active"] > 0 for t in transfers
    )


@pytest.mark.parametrize("case", ["timeout", "changed", "reject", "offline"])
def test_unknown_or_blocked(tmp_path, case):
    posts = []

    def route(req):
        if req.url.host == "a":
            if case == "offline":
                raise httpx.ConnectError("down")
            if req.url.path == "/batches":
                posts.append(req)
                if case == "timeout":
                    raise httpx.ReadTimeout("x")
                if case == "reject":
                    return httpx.Response(409)
            if case == "changed" and req.url.path.startswith("/internal/check/"):
                return httpx.Response(200, json={"match": False})
        return ok(req)

    c, key = fixture(tmp_path, route)
    for i in range(5):
        c.step(9999 + i * 60)
    a, b = c.db.view(key)["latest"]
    assert len(posts) == int(case != "offline")
    assert (
        a["state"]
        == {
            "timeout": "unknown",
            "changed": "isolated",
            "reject": "rejected",
            "offline": "blocked",
        }[case]
    )
    if case in ("reject", "offline"):
        assert b["state"] == "done"
