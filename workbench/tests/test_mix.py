"""Scheduling must not change model inputs, editorial decisions or queue admission."""

import asyncio
import runpy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Info

import pytest

from .test_control import fixture, ok


def test_queue_dormant_tasks_do_not_load_full_views_or_write_again(tmp_path, monkeypatch):
    c, first = fixture(tmp_path, ok)
    plan = c.db.view(first)["plan"]
    ids = [first]
    for _ in range(9):
        key = c.db.add(plan)
        c.db.seal(key, plan)
        c.db.confirm(key, "fp", {"sides": ["a"], "mode": "sequential"}, {"a": "a"})
        ids.append(key)
    first_a, first_b = c.db.view(first)["latest"]
    c.db.update(first_a["id"], "active", batch="a")
    c.db.update(first_b["id"], "cancelled")
    c.next[first_a["id"]] = 10
    c.step(1)
    assert all(c.db.view(k)["latest"][0]["state"] == "delayed" for k in ids[1:])
    with monkeypatch.context() as patch:
        patch.setattr(c.db, "view", lambda *a: pytest.fail("loaded a full task"))
        patch.setattr(c.db, "update", lambda *a, **k: pytest.fail("duplicate write"))
        c.step(2)
    grants = []

    def send(row, attempt, *args, **kwargs):
        grants.append(row["id"])
        c.db.update(attempt["id"], "active", batch="next")

    monkeypatch.setattr(c, "send", send)
    c.step(10)
    assert grants == [ids[1]]


def test_retry_replaces_unknown_in_queue_snapshot(tmp_path):
    c, key = fixture(tmp_path, ok)
    a, b = c.db.view(key)["latest"]
    c.db.update(a["id"], "unknown")
    c.db.update(b["id"], "cancelled")
    c.db.redo(key, "a", 1, True)
    assert [r["state"] for r in c.db.schedule()[key]] == ["waiting"]
    c.step(1)
    assert c.db.view(key)["latest"][0]["state"] == "active"


def test_overlap_package_cannot_be_activated_by_environment_or_rollback(tmp_path, monkeypatch):
    from tools.maac import parse, stage_ui

    monkeypatch.setenv("MAC_PHASE0", "A03")
    baseline = tmp_path / stage_ui(tmp_path)
    trial = tmp_path / stage_ui(tmp_path, mix_overlap=True)
    assert baseline != trial and (trial / "mix.py").is_file()
    assert not runpy.run_path(str(baseline / "performance.py"))["MIX"]
    policy = runpy.run_path(str(trial / "performance.py"))
    assert policy["MIX"]
    assert policy["active_flags"]("a", True)[-1] == "A03"
    assert policy["active_flags"]("a", False) == policy["active_flags"]("b", True) == ()
    with pytest.raises(SystemExit):
        parse(["web", "--native-review", "--mix-overlap"])
    with pytest.raises(ValueError):
        stage_ui(tmp_path, native_review=True, mix_overlap=True)
    (baseline / "mix.enabled").write_bytes(b"enhance:1\n")
    with pytest.raises(RuntimeError):
        stage_ui(tmp_path)


@pytest.mark.parametrize("free,seconds,overlap", [(True, 900, True), (False, 900, False), (True, 220, False)])
def test_worker_rechecks_slot_and_deadline_and_keeps_inputs(monkeypatch, free, seconds, overlap):
    from auto_clip.jobs import enhanced_delivery, runner
    from workbench.mix import scheduling

    native = enhanced_delivery._join_review
    job = Info(snapshot=Info(config=Info(execution=Info(job_timeout_s=900, max_encode_jobs=1))))
    store = Info(get=lambda key: job, encode_available=lambda limit: free and limit == 1)
    lease = Info(job_id="x", deadline_at=datetime.now(UTC) + timedelta(seconds=seconds))
    backend = Info(budget=Info(store=store, lease=lease))
    request, profile, context = object(), object(), Info(logical_call_id="enhance:1")
    events = []

    async def generate(self, req, selected, call):
        assert self is backend and req is request and selected is profile and call is context
        events.append("request")
        await asyncio.sleep(0)
        events.append("answer")
        return 7

    async def review():
        return await runner._MeteredBackend.generate(backend, request, profile, context)

    async def render():
        events.append("render")
        return 8

    monkeypatch.setattr(runner._MeteredBackend, "generate", generate)
    with scheduling(True):
        assert asyncio.run(enhanced_delivery._join_review(review, render)) == (7, 8)
    assert enhanced_delivery._join_review is native and runner._MeteredBackend.generate is generate
    assert events == (["request", "render", "answer"] if overlap else ["request", "answer", "render"])


@pytest.mark.parametrize("case", ["normal", "busy", "expired", "saved", "failed", "cancel"])
def test_first_render_only_during_eligible_model_wait(case):
    from workbench.mix import join, on_request
    events = []

    async def render():
        events.append("encode")
        try:
            if case == "cancel":
                await asyncio.Event().wait()
        finally:
            events.append("drained")
        return "base"

    async def review():
        events.append("scene")
        await asyncio.sleep(0)
        on_request(Info(logical_call_id="plan:1"))
        await asyncio.sleep(0)
        events.append("model")
        if case != "saved":
            on_request(Info(logical_call_id="enhance:1"))
        await asyncio.sleep(0)
        if case == "cancel":
            raise asyncio.CancelledError()
        events.append("selection")
        return "fallback" if case == "failed" else "selected"

    async def exercise():
        return await join(review, render, lambda budget: case not in {"busy", "expired"})

    if case == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(exercise())
        assert events == ["scene", "model", "encode", "drained"]
        return
    assert asyncio.run(exercise()) == ("fallback" if case == "failed" else "selected", "base")
    assert events[:2] == ["scene", "model"]
    assert events.count("encode") == 1
    assert (events.index("encode") < events.index("selection")) == (case in {"normal", "failed"})
