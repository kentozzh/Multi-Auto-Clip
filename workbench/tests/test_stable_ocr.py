import asyncio
import threading
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Info

import pytest


def test_cut_filter_preserves_frames_and_strict_validation():
    from auto_clip.enhanced import ocr, ocr_pool
    from workbench.stable_ocr import accelerated

    original = ocr_pool.verify
    req = dict(kind="cut", tasks=["file", "0", 0, 1000])
    req["id"] = ocr_pool.request_id(req)
    rows = [[0, [["  ", .60], ["word", .96]]], [250, [["word", .96]]], [500, [[" ", .56]]]]
    with accelerated(True, eligible=lambda _: True):
        checked = ocr_pool.verify({"id": req["id"], "rows": rows}, req)
        assert checked == [[0, [["word", .96]]], [250, [["word", .96]]], [500, []]]
        assert ocr.stable_lines(checked, 1000) == [(0, 500, "word")]
        for line in ([" ", 1.1], [" ", float("nan")], [" ", True], ["", .5], [None, .8], [" "]):
            with pytest.raises(RuntimeError):
                ocr_pool.verify({"id": req["id"], "rows": [[0, [line]]]}, req)
        with pytest.raises(RuntimeError):
            ocr_pool.verify({"id": "wrong", "rows": rows}, req)
        scene = dict(kind="scene", tasks=[["file", [[0, "1/2"]]]])
        scene["id"] = ocr_pool.request_id(scene)
        with pytest.raises(RuntimeError):
            ocr_pool.verify({"id": scene["id"], "rows": [[0, "1/2", [[" ", .5]]]]}, scene)
    assert ocr_pool.verify is original


def test_failed_cut_reports_timing_without_logging_input(monkeypatch, caplog):
    from auto_clip.enhanced import boundaries
    from workbench.stable_ocr import accelerated

    def expired(*args):
        raise TimeoutError("private-path")

    monkeypatch.setattr(boundaries, "_recognize", expired)
    source = Info(episode=Info(episode_index=17))
    with accelerated(True, eligible=lambda _: True), pytest.raises(TimeoutError):
        boundaries._recognize(source, 11979, datetime.now(UTC), None, None, None)
    assert "TimeoutError" in caplog.text and "11979" in caplog.text
    assert "remaining_ms=" in caplog.text and "private-path" not in caplog.text
    assert boundaries._recognize is expired


def test_release_contains_ocr_adapter_without_global_render_switch(tmp_path):
    import runpy
    from tools.maac import stage_ui

    package = tmp_path / stage_ui(tmp_path)
    assert (package / "stable_ocr.py").is_file()
    profile = runpy.run_path(str(package / "performance.py"))
    assert "A03" not in profile["active_flags"]("a", True)


def test_native_cut_loses_slot_while_scene_is_still_running():
    from auto_clip.enhanced import boundaries, frame_ocr, ocr_pool

    deadline = datetime.now(UTC) + timedelta(seconds=5)
    with ocr_pool.acquire(frame_ocr._OCR_SLOT, deadline, "scene"):
        with pytest.raises(TimeoutError, match="slot busy"):
            with ocr_pool.acquire(boundaries._OCR_SLOT, deadline, "cut"):
                pytest.fail("expected one shared native slot")


def test_shared_batch_releases_on_last_exit_and_never_crosses_batches():
    from workbench.stable_ocr import Session

    calls = []

    @contextmanager
    def create():
        calls.append("open")
        try:
            yield object()
        finally:
            calls.append("closed")

    async def check():
        session = Session(create)
        async with session.use("a") as left:
            async with session.use("a") as right:
                assert left is not None and left is right
                async with session.use("b") as other:
                    assert other is None
            assert calls == ["open"]
        assert calls == ["open", "closed"]
        with pytest.raises(RuntimeError, match="job error"):
            async with session.use("b") as other:
                assert other is not left
                raise RuntimeError("job error")
        assert calls == ["open", "closed", "open", "closed"]

    asyncio.run(check())


def test_start_failure_and_cancelled_start_never_orphan_workers():
    from workbench.stable_ocr import Session

    started, finish, closed = threading.Event(), threading.Event(), threading.Event()

    @contextmanager
    def open_pool():
        started.set()
        assert finish.wait(5)
        try:
            yield object()
        finally:
            closed.set()

    async def check():
        async with Session(lambda: (_ for _ in ()).throw(OSError())).use("a") as fallback:
            assert fallback is None
        session = Session(open_pool)

        async def work():
            async with session.use("a"):
                pytest.fail("cancelled job started")

        task = asyncio.create_task(work())
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()

    asyncio.run(check())


def test_retired_lane_does_not_disable_replacement_for_rest_of_series():
    from workbench.stable_ocr import Session

    async def check():
        session = Session(lambda: nullcontext(Info(damaged=False)))
        async with session.use("a") as pool:
            pool.damaged = True
            waiting = session.use("a")
            assert await waiting.__aenter__() is None
        try:
            async with session.use("a") as replacement:
                assert replacement is not None and replacement is not pool
        finally:
            await waiting.__aexit__(None, None, None)

    asyncio.run(check())


def test_render_flag_is_scoped_to_eligible_job(monkeypatch):
    from auto_clip.jobs import enhanced, enhanced_delivery
    from workbench.stable_ocr import accelerated

    monkeypatch.setenv("MAC_PHASE0", "A01,A02")
    store = Info(get=lambda key: Info(batch_id=key, job_id=key))
    async def execute(lease, *_):
        await asyncio.sleep(.01)
        assert enhanced.enabled("A01")
        return (enhanced.enabled("A03"), enhanced_delivery.enabled("A03"))

    monkeypatch.setattr(enhanced, "execute_enhanced", execute)

    async def check():
        pool = Info(bind=lambda *_: nullcontext())
        with accelerated(True, eligible=lambda batch: batch == "relay", factory=lambda: nullcontext(pool)):
            results = await asyncio.gather(*(enhanced.execute_enhanced(
                Info(job_id=key, epoch=n), store, None, None)
                for key, n in [("relay", 1), ("plain", 1), ("relay", 2)]))
            assert results == [(True, True), (False, False), (False, False)]
            assert not enhanced.enabled("A03")
        assert enhanced.execute_enhanced is execute

    asyncio.run(check())
