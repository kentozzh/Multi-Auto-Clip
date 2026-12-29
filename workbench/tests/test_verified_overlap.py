"""Speculative event reads cannot decide which render is accepted."""

import asyncio
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace as Info

import pytest


@pytest.mark.parametrize("case", ["pass", "invalid", "discard", "mutated", "failure", "busy", "recovery", "deferred"])
def test_event_reads_obey_native_publish_gates(tmp_path, monkeypatch, case):
    from auto_clip.jobs import enhanced, enhanced_delivery as delivery
    from workbench.verified_overlap import parallel_checks

    output, source = tmp_path / "clip", tmp_path / "source"
    output.write_bytes(b"ok")
    source.write_bytes(b"source")
    deadline = datetime.now(UTC) + timedelta(minutes=15)
    plan = object()
    decision = Info(selected=Info(plan=plan), changed_segments=(1,))
    sources = (object(),)
    media = {"e": Info(source=Info(path=source))}
    arrived, released = Event(), Event()
    seen = []

    def verify(path, choice, items, videos, cutoff):
        assert (path, choice, items, videos, cutoff) == (output, decision, sources, media, deadline)
        seen.append(path.read_bytes())
        arrived.set()
        assert released.wait(5)
        if case == "failure" and len(seen) == 1:
            raise OSError("speculative error")
        return "checked"

    def technical(*args, **kwargs):
        if case not in ("busy", "recovery"):
            assert arrived.wait(5)
        else:
            assert not arrived.is_set()
        released.set()
        if case == "invalid":
            raise ValueError("native rejection")
        return "report"

    async def deliver(*args, **kwargs):
        if case == "deferred":
            assert args[2] is None
            assert await kwargs["run_review"]() == (decision, {})
        clip = Info(render_attempt=2, media=Info(path=output))
        report = await asyncio.to_thread(delivery.check_bundle_technical, clip, plan, media, None,
                                         deadline, output_first=True)
        assert report == "report"
        if case == "discard":
            return "fallback"
        if case == "mutated":
            output.write_bytes(b"changed")
        return await asyncio.to_thread(delivery.verify_events, output, decision, sources, media, deadline)

    monkeypatch.setattr(enhanced, "deliver", deliver)
    monkeypatch.setattr(delivery, "check_bundle_technical", technical)
    monkeypatch.setattr(delivery, "verify_events", verify)
    log = Info(lease=Info(epoch=2 if case == "recovery" else 1))
    with parallel_checks(True, capacity=lambda: case != "busy"):
        async def review():
            return decision, {}
        call = (enhanced.deliver(log, (), None, None, sources, media, None, None, run_review=review)
                if case == "deferred" else enhanced.deliver(log, (), decision, {}, sources, media, None, None))
        if case == "invalid":
            with pytest.raises(ValueError, match="native rejection"):
                asyncio.run(call)
        else:
            assert asyncio.run(call) == ("fallback" if case == "discard" else "checked")
    assert len(seen) == (2 if case in ("failure", "mutated") else 1)
    assert delivery.verify_events is verify and enhanced.deliver is deliver
    assert delivery.check_bundle_technical is technical
