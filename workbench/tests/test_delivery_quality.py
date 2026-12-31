import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from workbench.delivery import export
from .test_control import fixture, ok
from .test_delivery import publish


def test_list_does_not_confuse_fully_delivered_warning_with_shortage(tmp_path):
    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30*i)
    b = c.db.view(key)["latest"][1]
    live = dict(b["live"], native="partial", partial=True, errors=1)
    c.db.update(b["id"], "done", live=live)
    assert c.db.summaries()[0]["display_status"] == "已交足，有告警"
    c.db.update(b["id"], "done", live=dict(live, selected=0, ready=0, expected=0))
    assert c.db.summaries()[0]["display_status"] == "部分交付"
    c.db.update(b["id"], "done", live=dict(live, native="failed", selected=0, ready=0, expected=0))
    assert c.db.summaries()[0]["display_status"] == "部分交付（高光失败）"


def test_history_conflict_and_rejection_are_distinct():
    from workbench.batch_report import _narrative
    summary = dict(total=2, completed=0, partial=0, failed=1, skipped=1, blocked=0,
                   verified=0, reused=0, selected=0)
    costs = dict(estimated_cny="0", partial=False)
    text = _narrative(dict(summary=summary, costs=costs, historical_costs=costs,
                           series=[dict(variants={}, reasons=["HISTORY_CONFLICT"])],
                           issues=[dict(code="SUBMISSION_REJECTED", state="open")], final=True))
    assert "历史冲突" in text and "提交被拒" in text


def test_reports_keep_all_paths_and_count_unique_files(tmp_path, monkeypatch):
    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30*i)
    monkeypatch.setattr("workbench.intake.probe", lambda *_: 8)
    root = publish(c, key, data=b"same video")
    result = export(c, root, key)
    data = json.loads((root / result["report"]).read_text(encoding="utf8"))
    assert result["files"] == 3 and result["unique_files"] == 1
    assert sorted(data["duplicates"][0]["files"]) == sorted(f["file"] for f in data["files"])
    assert len(list(root.rglob("*.mp4"))) == 3


def test_failed_shortlist_is_counted_even_without_output_rows(tmp_path):
    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30*i)
    folder = publish(c, key)
    b = c.db.view(key)["latest"][1]
    c.db.update(b["id"], "done", live=dict(b["live"], items=[], selected=0, ready=0,
                expected=0, native="failed", partial=True, reason="Shortlist exceeded max_tokens=8192"))
    result = export(c, folder, key)
    assert result["missing"] == 2 and result["files"] == 1
    data = json.loads((folder / result["report"]).read_text(encoding="utf8"))
    assert {x["variant"] for x in data["missing"]} == {"highlight", "prefixed"}


@pytest.mark.parametrize("terminal", [False, True])
def test_timeout_completes_only_open_enhancement_attempt(monkeypatch, terminal):
    from auto_clip.jobs import runner
    from auto_clip.providers.base import CallContext, CallEvent
    from workbench.mix import track_enhancement
    events = []

    class Recorder:
        async def record(self, event):
            events.append(event)

    async def generate(self, request, profile, ctx):
        event = CallEvent(logical_call_id="enhance:1", attempt_no=1, phase="generate",
                          event_type="started", at=datetime.now(UTC)-timedelta(seconds=2))
        await ctx.recorder.record(event)
        if terminal:
            await ctx.recorder.record(event.model_copy(update={"event_type":"succeeded"}))
        raise asyncio.CancelledError

    monkeypatch.setattr(runner._MeteredBackend, "generate", generate)
    ctx = CallContext("job", "enhance:1", datetime.now(UTC), "edit_planning", Recorder())
    with track_enhancement(), pytest.raises(asyncio.CancelledError):
        asyncio.run(runner._MeteredBackend.generate(NS(), None, None, ctx))
    assert [e.event_type for e in events] == ["started", "succeeded" if terminal else "failed"]
    if not terminal:
        assert events[-1].error_code == "job_deadline_exceeded" and events[-1].elapsed_ms >= 2000
    assert runner._MeteredBackend.generate is generate
