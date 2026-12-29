import pytest

from workbench.resources import Capacity, estimate, outstanding
from .test_outstanding import prior


PLAN = {"bytes": 100_000_000, "episodes": [{"duration": 92}, {"duration": 150.2}]}
ORDER = dict(mode="relay", sides=["a", "b"], max_files=144, total=84, target=30,
             variants=["highlight", "prefixed"])
GIB = 2**30
MB = 10**6


@pytest.mark.parametrize("sides,mixes,variants,target,expected_mb", [
    (["a"], 84, [], 0, 16800),
    (["b"], 0, ["highlight"], 30, 1200),
    (["b"], 0, ["prefixed"], 30, 5400),
    (["b"], 0, ["highlight", "prefixed"], 30, 6600),
    (["a","b"], 84, ["highlight","prefixed"], 30, 23400),
])
def test_weight_requested_versions_and_keep_working_budget(sides, mixes, variants, target, expected_mb):
    order = dict(sides=sides, total=mixes, variants=variants, target=target,
                 max_files=mixes + target * len(variants))
    assert estimate(PLAN, order) == 10*GIB + ((2+len(sides))*100 + expected_mb)*MB


def test_longest_episode_increases_only_full_episode_exports():
    long = dict(PLAN, episodes=[{"duration": 332.901}, {"duration": 100}])
    assert estimate(long, ORDER) - estimate(PLAN, ORDER) == 153*30*MB
    simple = dict(ORDER, variants=["highlight"], max_files=114)
    assert estimate(long, simple) == estimate(PLAN, simple)


def test_no_discount_for_incomplete_duration_or_unknown_counts():
    old = 10*GIB + (400+144*360)*MB
    assert estimate(dict(PLAN, episodes=[{}, {"duration": 150}]), ORDER) == old
    assert estimate(PLAN, dict(ORDER, max_files=145)) == old+360*MB
    assert estimate(PLAN, {"sides": ["a","b"], "max_files": 144}) == old


def test_relay_subtracts_only_the_verified_version():
    row = prior()
    b = row["latest"][1]
    b["state"] = "active"
    b["live"].update(native="running", ready=1, items=[dict(status="ready", path="/b", variant="highlight")])
    first = estimate(PLAN, outstanding(row))
    assert first == 10*GIB + (400 + 115*200 + 79*40 + 80*180)*MB
    b["live"]["items"][0]["variant"] = "prefixed"
    assert first - estimate(PLAN, outstanding(row)) == 140*MB
    b["live"]["items"][0].pop("variant")
    assert outstanding(row) == row["choice"]


def test_relaxed_threshold_keeps_safety_margin_and_reservations():
    space = dict(ram=20000, vram=6000, disk=33000, cpu=1, gpu=1, nvenc=1, nvdec=1)
    gate = Capacity(lambda: space)
    assert gate("a", PLAN, ORDER) is None
    space["disk"] = 32937
    assert gate("a", PLAN, ORDER)
    space["disk"] = 33000
    assert gate("b", PLAN, ORDER, reservations=[(PLAN, outstanding(prior()))])
    assert gate.last["reserved_bytes"] == (400 + 115*200)*MB
    space["disk"] = 56000
    assert gate("b", PLAN, ORDER, reservations=[(PLAN, outstanding(prior()))]) is None
    space["cpu"] = 95
    assert gate("b", PLAN, ORDER).startswith("CPU")


def test_separate_export_drive_budgets_the_remaining_mix_as_well(monkeypatch):
    from types import SimpleNamespace
    from workbench import resources

    exports = SimpleNamespace(resolve=lambda: SimpleNamespace(drive="other"))
    disk = SimpleNamespace(free=46_399_999_999)
    monkeypatch.setattr(resources.shutil, "disk_usage", lambda path: disk)
    gate = Capacity(lambda: dict(ram=20000, vram=6000, disk=70000, cpu=1, gpu=1, nvenc=1, nvdec=1),
                    exports=exports)
    pending = [(PLAN, outstanding(prior()))]
    assert gate("b", PLAN, ORDER, reservations=pending) == "归档磁盘空间不足"
    disk.free += 1
    assert gate("b", PLAN, ORDER, reservations=pending) is None
