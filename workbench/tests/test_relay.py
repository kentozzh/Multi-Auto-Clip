"""Two adjacent full-output series may share the existing one-A, one-B ceiling."""

import pytest

from workbench.contracts import options
from workbench.intake import Gate
from workbench.resources import Capacity
from .test_control import fixture, ok


def queued(root, n=3):
    c, first = fixture(root, ok)
    keys = [first] + [fixture(root, ok)[1] for _ in range(n - 1)]
    c.enable_staggered(relay=True)
    with c.db.tx() as sql:
        sql.execute("UPDATE series SET choice=json_set(choice,'$.mode','relay')")
    c.admit = Capacity(lambda: dict(cpu=1, gpu=0, nvenc=0, nvdec=0, disk=50000,
                                    ram=16000, vram=7000))
    return c, keys


def states(c, keys):
    return [[r["state"] for r in c.db.view(k)["latest"]] for k in keys]


def tail(c, key, side):
    for a in c.db.view(key)["latest"]:
        c.db.update(a["id"], "active" if a["side"] == side else "done",
                    batch=a["side"], live={"ready": 1})
        c.next[a["id"]] = 100


@pytest.mark.parametrize("slow", ["a", "b"])
def test_adjacent_handoff_has_disk_reservation_and_exactly_one_of_each(tmp_path, slow):
    c, keys = queued(tmp_path)
    tail(c, keys[0], slow)
    c.step(5)
    expected = ["active", "delayed"] if slow == "b" else ["delayed", "active"]
    assert states(c, keys)[1:] == [expected, ["delayed", "delayed"]]
    assert c.admit.last["parallel"] and c.admit.last["reserved_bytes"] > 0
    other = next(a for a in c.db.view(keys[1])["latest"] if a["state"] == "active")
    c.next[other["id"]] = 200
    c.step(101)
    assert states(c, keys)[0] == ["done", "done"]
    if slow == "a":
        assert states(c, keys)[1] == ["active", "active"]
    else:
        assert states(c, keys)[1] == ["active", "delayed"]
    assert states(c, keys)[2] == ["delayed", "delayed"]


@pytest.mark.parametrize("reason", ["pause", "unknown", "staggered", "sequential", "unready", "blocked",
                                    "failed", "query_error", "retry"])
def test_handoff_does_not_pass_an_unsafe_or_unconfirmed_neighbor(tmp_path, reason):
    c, keys = queued(tmp_path)
    tail(c, keys[0], "a")
    a, b = c.db.view(keys[0])["latest"]
    if reason in ("staggered", "sequential"):
        with c.db.tx() as sql:
            sql.execute("UPDATE series SET choice=json_set(choice,'$.mode',?) WHERE id=?", (reason, keys[1]))
    elif reason == "unready":
        c.db.update(a["id"], "active", live={"ready": 0})
    elif reason == "blocked":
        c.db.update(b["id"], "blocked")
    elif reason == "failed":
        c.db.update(b["id"], "done", live={"ready": 0, "native": "failed"})
    elif reason == "query_error":
        c.db.update(a["id"], "active", why="unavailable")
    elif reason == "retry":
        with c.db.tx() as db:
            db.execute("UPDATE attempts SET attempt=2 WHERE task=?", (keys[1],))
    else:
        c.db.update(a["id"], "paused" if reason == "pause" else "unknown")
    c.step(5)
    assert all("active" not in sides for sides in states(c, keys)[1:])


def test_pressure_falls_back_and_never_skips_the_first_waiting_show(tmp_path):
    c, keys = queued(tmp_path)
    tail(c, keys[0], "a")
    c.admit = Capacity(lambda: dict(cpu=98, gpu=0, nvenc=0, nvdec=0, disk=50000,
                                    ram=16000, vram=7000))
    c.step(5)
    assert states(c, keys)[1:] == [["delayed", "resource"], ["delayed", "delayed"]]
    assert not any(e["type"] == "sending" for k in keys[1:] for e in c.db.events(k))


def test_only_full_orders_can_choose_relay(tmp_path):
    c, keys = queued(tmp_path, 1)
    plan = c.db.view(keys[0])["plan"]
    assert "relay" in c.schedules(plan)
    assert "relay" not in c.schedules(dict(plan, focus={"side": "a"}))
    assert options(plan, True, True, 1, ["highlight", "prefixed"], "relay", c.modes(plan))["mode"] == "relay"
    with pytest.raises(Gate):
        options(plan, True, True, 1, ["highlight"], "relay", c.modes(plan))


@pytest.mark.parametrize("trace", [
    [(1, 20, 10), (2, 10, 30), (1, 20, 10)],
    [(1, 10, 22), (1, 25, 10), (1, 12, 13)],
    [(1, 10, 9)] * 3,
    [(1, 30, 7)] * 3,
    [(1, 5, 1)] * 3,
])
def test_relay_fifo_both_critical_paths_and_ties(tmp_path, trace):
    from tools.relay_replay import replay

    old = replay(tmp_path, trace, "staggered")
    new = replay(tmp_path, trace, "relay")
    assert new["seconds"] <= old["seconds"]
    assert new["starts"][0] == old["starts"][0] == dict(a=0, b=1)
    for side in "ab":
        starts = [row[side] for row in new["starts"]]
        assert starts == sorted(starts)
