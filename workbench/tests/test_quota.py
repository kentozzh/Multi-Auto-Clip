import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

from workbench.quota import Denied, Quota, settings
from workbench.resources import Capacity
from workbench.tests.test_control import fixture, ok

CONFIG = {"group": "test01", "limit": 1, "wait_ms": 500}
ROW = {
    "ram": 20000,
    "vram": 7600,
    "disk": 90000,
    "cpu": 20,
    "gpu": 10,
    "nvenc": 0,
    "nvdec": 0,
}


def test_off_and_validation(tmp_path):
    assert settings(tmp_path) is None
    for bad in (
        {"limit": True},
        {"rpm": -1},
        {"key": "secret"},
        {"group": "a/b"},
        {"tpm": 50, "bound": 55},
    ):
        with pytest.raises(ValueError):
            Quota(tmp_path, CONFIG | bad, create=True)
    (tmp_path / "quota.json").write_text(json.dumps(CONFIG))
    with pytest.raises(ValueError):
        settings(tmp_path)


def test_bounded_fair_queue(tmp_path):
    clock = [100.0]
    q = Quota(
        tmp_path,
        CONFIG | {"rpm": 3, "tpm": 10, "bound": 6},
        create=True,
        clock=lambda: clock[0],
    )
    x = q.enqueue("a", "planning")
    assert q.acquire(x)
    y = q.enqueue("a", "planning")
    z = q.enqueue("b", "review")
    assert not q.acquire(y)
    x.tokens = 3
    q.finish(x)
    assert not q.acquire(y)
    assert q.acquire(z)
    q.finish(z)
    assert not q.acquire(y)  # unknown usage retains reservation
    clock[0] += 61
    with pytest.raises(Denied):
        q.acquire(y)
    with q.hold("b", "window") as t:
        t.tokens = 7
    assert not q.healthy()


def test_rpm_exception_and_missing(tmp_path):
    q = Quota(tmp_path, CONFIG | {"wait_ms": 60, "rpm": 1}, create=True)
    with pytest.raises(KeyError), q.hold("b", "review"):
        raise KeyError
    with pytest.raises(Denied), q.hold("a", "planning"):
        pytest.fail("unbounded")
    with closing(sqlite3.connect(q.path)) as db:
        assert [
            r[0] for r in db.execute("SELECT state FROM tickets ORDER BY rowid")
        ] == ["closed", "expired"]
    q.path.rename(tmp_path / "old")
    assert not q.healthy()
    with pytest.raises(Denied):
        q.enqueue("b", "review")
    assert not q.path.exists()


def test_cancel_releases_without_replay(tmp_path):
    q = Quota(tmp_path, CONFIG, create=True)

    async def run():
        async def wait():
            async with q.ahold("a", "planning", 1):
                await asyncio.sleep(10)

        for active in (True, False):
            if not active:
                t = q.enqueue("b", "window")
                assert q.acquire(t)
            w = asyncio.create_task(wait())
            await asyncio.sleep(0.05)
            w.cancel()
            with pytest.raises(asyncio.CancelledError):
                await w
            if not active:
                q.finish(t)
            with q.hold("b", "review"):
                pass

    asyncio.run(run())


def test_restart_unconfirmed(tmp_path):
    q = Quota(tmp_path, CONFIG, create=True)
    assert q.acquire(q.enqueue("a", "planning"))
    with pytest.raises(Denied):
        Quota(tmp_path, CONFIG, create=True)
    with pytest.raises(Denied):
        Quota(tmp_path, CONFIG | {"limit": 2})


def test_across_series(tmp_path):
    c, k = fixture(tmp_path, ok)
    _, other = fixture(tmp_path, ok)
    c.multi = True
    c.quota = Quota(tmp_path, CONFIG, create=True)
    c.admit = Capacity(lambda: ROW)
    c.step(1)
    assert [a["state"] for a in c.db.view(other)["latest"]] == ["delayed", "delayed"]
    c.step(22)
    assert [a["state"] for a in c.db.view(k)["latest"]] == ["done", "active"]
    assert [a["state"] for a in c.db.view(other)["latest"]] == ["active", "delayed"]
    assert c.admit.last["reserved_bytes"] > 0
    for t in (42, 62, 82):
        c.step(t)
    for key in (k, other):
        assert c.db.view(key)["status"] == "全部交付"
        assert sum(e["type"] == "sending" for e in c.db.events(key)) == 2


def test_pressure_and_broker(tmp_path):
    c, k = fixture(tmp_path, ok)
    _, other = fixture(tmp_path, ok)
    c.multi = True
    c.quota = Quota(tmp_path, CONFIG, create=True)
    c.admit = Capacity(lambda: ROW | {"vram": 4100})
    c.step(1)
    c.step(22)
    assert c.db.view(other)["latest"][0]["state"] == "active"
    assert c.db.view(k)["latest"][1]["state"] == "resource"
    c.quota.path.rename(tmp_path / "disconnected")
    c.step(42)
    for key in (k, other):
        assert [a["state"] for a in c.db.view(key)["latest"]] == ["done", "blocked"]
        assert sum(e["type"] == "sending" for e in c.db.events(key)) == 1


def test_paused_reserves_without_blocking_other_branch(tmp_path):
    c, key = fixture(tmp_path, ok)
    c.multi = True
    c.quota = Quota(tmp_path, CONFIG, create=True)
    c.admit = Capacity(lambda: ROW)
    c.step(1)
    active = c.db.view(key)["latest"][0]
    c.db.update(active["id"], "paused", expect="active")
    c.next[active["id"]] = 100
    c.step(2)
    assert [a["state"] for a in c.db.view(key)["latest"]] == ["paused", "active"]
    assert c.admit.last["reserved_bytes"] == 0
    assert c.admit.last["parallel"] is True


def test_unknown_across_tasks_blocks_all_new_grants(tmp_path):
    c, key = fixture(tmp_path, ok)
    _, other = fixture(tmp_path, ok)
    c.multi = True
    c.quota = Quota(tmp_path, CONFIG, create=True)
    c.admit = Capacity(lambda: ROW)
    c.step(1)
    active = c.db.view(key)["latest"][0]
    c.db.update(active["id"], "unknown", expect="active")
    c.step(22)
    assert [a["state"] for a in c.db.view(key)["latest"]] == ["unknown", "delayed"]
    assert [a["state"] for a in c.db.view(other)["latest"]] == ["delayed", "delayed"]


def test_failed_release_never_replaces_native_error(tmp_path):
    q = Quota(tmp_path, CONFIG, create=True)
    with pytest.raises(KeyError, match="original"), q.hold("a", "review"):
        q.path.rename(tmp_path / "interrupted")
        raise KeyError("original")
    assert q.fault.exists()
    assert not q.healthy()
