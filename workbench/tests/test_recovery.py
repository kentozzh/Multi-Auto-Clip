"""Faults at boundaries where a blind retry might start paid work twice."""

import httpx
import pytest

from workbench.control import Coordinator
from workbench.delivery import export
from workbench.intake import Gate
from workbench.ledger import Ledger

from .test_control import fixture, ok


def test_lost_receipt_reconcile_and_reopen_database(tmp_path):
    posts = []

    def route(req):
        if req.url.path == "/batches":
            posts.append(req.url.host)
            if req.url.host == "a":
                raise httpx.ReadTimeout("lost")
        if req.url.path == "/api/batches":
            return httpx.Response(
                200, json={"batches": [{"batch_id": "a"}], "total": 1}
            )
        return ok(req)

    old, key = fixture(tmp_path, route)
    old.step(100)
    c = Coordinator(Ledger(tmp_path), old.clients, old.bindings, old.admit)
    c.db.recover()
    c.step(130)
    r = c.db.view(key)
    a = r["latest"][0]
    assert a["state"] == "unknown" and c.reconcile(r, a) == ["a"]
    assert c.reconcile(r, a, "a") == ["a"]
    for i in range(4):
        c.step(200 + i * 15)
    assert posts == ["a", "b"] and c.db.view(key)["status"] == "全部交付"


def test_poll_recovers_and_export_isolated(tmp_path):
    requests = []

    def route(req):
        requests.append(req.url.path)
        if req.url.path == "/batches/a" and requests.count("/batches/a") == 1:
            return httpx.Response(404)
        return ok(req)

    c, key = fixture(tmp_path, route)
    c.step(10)
    c.step(15)
    assert c.db.view(key)["latest"][0]["state"] == "active"
    c.step(60)
    assert c.db.view(key)["latest"][0]["state"] == "done"
    a = c.db.view(key)["latest"][0]
    c.db.update(a["id"], "isolated", why="identity")
    data = export(c, tmp_path / "output", key, attempt=a["id"])
    assert data["missing"] == 1 and data["files"] == 0
    assert requests.count("/batches") == 2 and requests.count("/batches/a") == 2


def test_disk_wait_then_redo_only_b(tmp_path):
    calls = []

    def route(req):
        if req.url.path == "/batches":
            calls.append((req.url.host, b"\r\ntrue\r\n" in req.read()))
        return ok(req)

    c, key = fixture(tmp_path, route)
    c.admit = lambda *_: "low"
    c.step(1)
    assert not calls
    c.admit = lambda *_: None
    for i in range(4):
        c.step(100 + i * 30)
    with pytest.raises(Gate):
        c.db.redo(key, "b", 1, True, native=True)
    c.db.redo(key, "b", 1, True)
    for i in range(3):
        c.step(400 + i * 30)
    assert calls == [("a", False), ("b", False), ("b", True)]
    assert len(c.db.view(key)["attempts"]) == 3
