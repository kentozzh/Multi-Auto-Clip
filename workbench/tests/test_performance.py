import os

import pytest

from workbench.performance import active_flags, apply_profile


def test_profile_is_closed_and_reversible(monkeypatch):
    monkeypatch.setenv("MAC_PHASE0", "A_CLOCK,A03,B04")
    monkeypatch.setenv("MAC_REPLAY_STABLE_PROXY", "0")
    assert active_flags("a", False) == ()
    assert active_flags("b", True) == ()
    flags = active_flags("a", True)
    assert flags == ("A01", "A02", "A04", "A05")
    apply_profile("a", True)
    assert os.environ["MAC_PHASE0"] == ",".join(flags)
    assert os.environ["MAC_REPLAY_STABLE_PROXY"] == "0"
    apply_profile("a", False)
    assert os.environ["MAC_PHASE0"] == ""
    with pytest.raises(ValueError):
        apply_profile("unknown", True)


def test_staged_profile_and_rollback_have_distinct_packages(tmp_path):
    from tools.maac import stage_ui
    optimized = stage_ui(tmp_path)
    original = stage_ui(tmp_path, native_review=True)
    assert original != optimized
    assert (tmp_path / optimized / "worker.py").is_file()
    assert (tmp_path / optimized / "prefix.py").is_file()
    assert (tmp_path / original / "native.py").read_bytes() == (
        tmp_path / optimized / "native.py"
    ).read_bytes()
    assert stage_ui(tmp_path) == optimized


def test_timings_keep_unknowns_separate():
    from workbench.progress import stage_times

    samples = [
        dict(stage="perception", elapsed_ms=310, cache_hit=True),
        dict(stage="perception", elapsed_ms=1200, cache_hit=False),
        dict(stage="perception", elapsed_ms=None, cache_hit=True),
        dict(stage="render", elapsed_ms=107),
    ]
    assert stage_times("a", dict(history={"job": {"stages": samples}})) == {
        "perception": {"ms": 1510, "hits": 1, "measured": 2},
        "render": {"ms": 107, "hits": 0, "measured": 0},
    }
    summary = stage_times("b", dict(timings=dict(
        analysis_wall_seconds=11.4381, window_wall_seconds=9, window_count=2,
        cached_windows=1, selection_wall_seconds=None, publish_wall_seconds=0)))
    assert summary == {"analysis": {"ms": 11438, "hits": 1, "measured": 2},
                       "publish": {"ms": 0}}


def test_worker_profile_mismatch_blocks_submission(tmp_path):
    from .test_control import fixture, ok

    c, key = fixture(tmp_path, ok)
    c.review["a"] = ["A01"]
    c.send(c.db.view(key), c.db.view(key)["latest"][0])
    a = c.db.view(key)["latest"][0]
    assert a["state"] == "blocked" and not a["sent"]


def test_worker_starts_only_with_explicit_profile(tmp_path):
    from tools.maac import stage_ui
    import runpy

    for disabled in (True, False):
        folder = tmp_path / stage_ui(tmp_path, native_review=disabled)
        profile = runpy.run_path(str(folder / "performance.py"))
        assert profile["REVIEW"] is (not disabled)
        assert bool(profile["active_flags"]("a", profile["REVIEW"])) is (not disabled)
        assert profile["active_flags"]("b", profile["REVIEW"]) == ()
    (folder / "review.enabled").write_bytes(b"A03")
    assert runpy.run_path(str(folder / "performance.py"))["REVIEW"] is False
    with pytest.raises(RuntimeError):
        stage_ui(tmp_path)


def test_queue_forecast_uses_work_time_and_stops_at_unknown_wait(tmp_path):
    from workbench.ledger import Ledger
    from workbench.web import create
    from workbench.control import Coordinator
    from fastapi.testclient import TestClient

    db = Ledger(tmp_path)
    def add_task(total):
        plan = dict(title="剧", first=1, episodes=[], source="files", fingerprint="f")
        key = db.add(plan)
        db.seal(key, plan)
        db.confirm(key, "f", dict(sides=["a"], mode="sequential", total=total), {"a": "fixed"})
        return key

    completed, running, ahead, target = [add_task(n) for n in (10, 10, 5, 20)]
    with db.tx() as sql:
        sql.execute("""UPDATE attempts SET state='done',started=1,sent=500,finished=800,
                       live='{"ready":10,"total":10,"closed":10,"errors":0}' WHERE task=?""", (completed,))
        sql.execute("""UPDATE attempts SET state='active',sent=801,accepted=802,checked=882,
                       live='{"ready":4,"total":10,"closed":4}' WHERE task=?""", (running,))
    app = create(Coordinator(db, {}, {}, None), tmp_path / "output", 8100)
    with TestClient(app, base_url="http://127.0.0.1:8100", headers={"x-workbench": "1"}) as api:
        def estimate():
            return api.get("/api/task/" + target + "?compact=true").json().get("queue")

        # 6 remaining at 20s, 5 waiting and 20 own at 30s. Prior queue wait is not work.
        assert estimate() == dict(ahead=2, start_in=270, finish_in=870)
        with db.tx() as sql:
            sql.execute("UPDATE attempts SET state='paused' WHERE task=?", (running,))
        assert estimate() is None
