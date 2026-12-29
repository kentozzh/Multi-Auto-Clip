import hashlib
import json

import pytest

from workbench import delivery
from workbench.audit import check_report
from workbench.intake import Gate, draft
from .test_control import fixture, ok
from .test_web import desk


def test_summary_search_pagination_and_latest(desk, monkeypatch):
    api, c = desk
    key = c.db.keys()[0]
    for i in range(4):
        c.step(100 + 30 * i)
    c.db.redo(key, "a", 1, True)
    other = c.db.add(draft("第%二部", 1, ["1.mp4"]))
    expected = c.db.view(key)["status"]
    monkeypatch.setattr(c.db, "view", lambda *_: pytest.fail("read full detail"))
    assert api.get("/api/tasks?page=1&limit=1").json()["items"][0]["id"] == other
    page = api.get("/api/tasks?page=2&limit=1").json()
    assert page["total"] == 2 and page["active"]
    item, = page["items"]
    assert item["status"] == expected and item["ready"] == 2
    assert item["sides"] == {"a": "waiting", "b": "done"}
    assert api.get("/api/tasks?page=1&q=%25").json()["total"] == 1
    assert len(api.get("/api/tasks").json()) == 2
    assert api.get("/api/tasks?page=0").status_code == 422


def test_actual_version_export_hash_once_and_no_silent_mismatch(tmp_path, monkeypatch):
    body = b"video"
    digest = hashlib.sha256(body).hexdigest()

    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30 * i)
    a = c.db.view(key)["latest"][0]
    a["live"]["items"][0]["outcome"] = "fallback"
    c.db.update(a["id"], "done", live=a["live"])
    from .test_delivery import publish
    root = publish(c, key, body)
    calls = []
    checksum = delivery.checksum

    def counted(path):
        calls.append(path)
        return checksum(path)

    monkeypatch.setattr(delivery, "checksum", counted)
    for _ in range(2):
        calls.clear()
        result = delivery.export(c, root, key, a["id"], "fallback")
        assert result["files"] == 1 and len(calls) == 1
        data = json.loads((root / result["report"]).read_text(encoding="utf8"))
        assert data["files"][0]["sha256"] == digest
        assert data["files"][0]["outcome"] == "fallback"
        assert data["scope"] == {"attempt_id": a["id"], "version": "fallback"}
        assert data["files"][0]["file"] == "混剪/x.mp4"
        assert (root / result["report"]).parent == root / "剧"
        check_report(data)
        with pytest.raises(Gate):
            check_report(dict(data, files=[]))
    with pytest.raises(Gate):
        delivery.export(c, root, key, a["id"], "enhanced")
    with pytest.raises(Gate):
        delivery.export(c, root, key, 0)
    with pytest.raises(Gate):
        delivery.export(c, root, key, a["id"], "bad")
    path = calls[-1]

    def changed(p):
        value = checksum(p)
        if p == path:
            p.write_bytes(b"swapped")
        return value

    monkeypatch.setattr(delivery, "checksum", changed)
    result = delivery.export(c, root, key, a["id"], "fallback")
    data = json.loads((root / result["report"]).read_text(encoding="utf8"))
    assert all(f["sha256"] == digest and
               ((root / result["report"]).parent / f["file"]).read_bytes() == body
               for f in data["files"])


def test_costs_eta_and_unknowns(desk):
    api, c = desk
    key = c.db.keys()[0]
    for i in range(4):
        c.step(100 + 30 * i)
    a, b = c.db.view(key)["latest"]
    for attempt, amount in [(a, "0.01001"), (b, 0.02002)]:
        live = attempt["live"]
        if attempt is a:
            live["history"]["x"]["usage"].update(estimated_cost_cny=amount, unpriced_calls=0)
        else:
            live["timings"] = {"model_cost": {
                "estimated_cny": amount, "requests": 3, "metered_requests": 2
            }}
        c.db.update(attempt["id"], "done", live=live)
    url = f"/api/task/{key}?compact=true"
    row = api.get(url).json()
    assert row["summary"]["cny"] == "0.03003"
    assert row["summary"]["partial"] and row["summary"]["calls"] == 5
    assert row["attempts"][0]["metrics"]["jobs"]["x"]["cny"] == "0.01001"
    assert "history" not in row["attempts"][0]["live"]
    assert "history" in api.get(f"/api/task/{key}/report").json()["task"]["latest"][0]["live"]
    c.db.redo(key, "b", 1, True)
    summary = api.get(url).json()["summary"]
    assert summary["cny"] == "0.01001" and summary["partial"]
    from workbench.progress import metrics
    active = dict(a, state="active", accepted=10, checked=70, live={"closed": 2, "total": 6})
    assert metrics(active)["remaining"] == 120
    assert metrics(dict(active, state="paused"))["remaining"] is None
    assert metrics(active)["cny"] is None


def test_inline_preview_range_and_mark(desk, monkeypatch):
    api, c = desk
    key = c.db.keys()[0]
    for i in range(4):
        c.step(100 + 30 * i)
    a = c.db.view(key)["latest"][0]
    url = f"/api/{key}/file/{a['id']}/0"
    path = c.db.root / "sample.mp4"
    path.write_bytes(b"abcdefgh")
    monkeypatch.setattr("workbench.web.deliver", lambda *_: path)
    response = api.get(url+"?preview=true", headers={"Range": "bytes=2-5"})
    assert response.status_code == 206 and response.content == b"cdef"
    assert response.headers["content-disposition"].startswith("inline")
    assert api.get(url).headers["content-disposition"].startswith("inline")
    mark = {"ms": 1234, "text": "剪口", "job": "x", "variant": "enhanced", "label": "0–1"}
    assert api.post(url+"/mark", json=mark).is_success
    for bad in [{"ms": -1}, {"job": "other"}, {"text": " "}]:
        assert api.post(url+"/mark", json=mark | bad).status_code == 422
    row = api.get(f"/api/task/{key}").json()
    assert row["marks"][0]["ms"] == 1234 and row["marks"][0]["text"] == "剪口"
    assert len(row["attempts"]) == 2
    c.db.update(a["id"], "isolated")
    assert api.get(url+"?preview=true").status_code == 422
    assert api.post(url+"/mark", json=mark).status_code == 422
