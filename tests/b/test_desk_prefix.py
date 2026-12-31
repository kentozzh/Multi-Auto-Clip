"""Verify that prefixed exports preserve screening inputs, rank and fallback behavior."""
from io import BytesIO
import json
import threading

import httpx
import pytest

from clipper import batch, media, model
from clipper.media import Span
from clipper.selection import Evidence, Pick, Ranking
from clipper.store import Store
from clipper.timeline import Timeline, Track


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "offline-only")
    monkeypatch.setenv("DASHSCOPE_BASE_URL", "https://invalid.example")
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("Unexpected model request"))


def _worker(root, variants=("highlight",), count=2):
    store = Store(root / "jobs")
    store.create_batch([("episode.mp4", BytesIO(b"source"))], set(variants), count)
    client = model.QwenModel()
    client.begin_batch()
    return batch.Batch(store.claim_next(), store, client)


def _timeline(duration):
    return Timeline(tracks=[Track(number=1, start=0, end=duration, audio=False,
                                  width=64, height=48, origin=0)],
                    ends=[duration], subtitles=[], issues=[])


def _response(value):
    return httpx.Response(200, request=httpx.Request("POST", "https://invalid.example"),
                          json={"choices": [{"message": {"content": json.dumps(value)}}]})


def _verdict(title):
    return dict(title=title, matches_event=True, missing_payoff=False, broken_speech=False,
                misleading=False, missing_referent=False, abrupt_audio=False, requires_backstory=False,
                opening=4, conflict=4, ending=4, comment="A distinct ending.")


@pytest.mark.parametrize("changed,blocked", [(False, False), (True, False), (False, True)])
def test_prefixed_preparation_keeps_real_screening_bodies_and_publish_order(tmp_path, monkeypatch, changed, blocked):
    from types import SimpleNamespace
    from workbench import prefix, resources

    monkeypatch.setenv("CLIPPER_REVIEW_PREFETCH", "1")
    monkeypatch.setenv("MAC_PHASE0", "")
    monkeypatch.setattr(batch, "assess_opening", lambda *a, **kw: {"risks": []})
    monkeypatch.setattr(model, "_simple_mp4", lambda _: True)
    monkeypatch.setattr(resources, "snapshot", lambda: dict(
        ram=20000, vram=6500, disk=50000, nvenc=0, nvdec=0, gpu=4, cpu=10))
    monkeypatch.setattr(prefix, "allowed", lambda home, job: True)
    if blocked:
        def blocked_offer(*args):
            raise RuntimeError("thread unavailable")
        monkeypatch.setattr(prefix, "offer_pick", blocked_offer)
    clips = [(17000, 23000), (27000, 37000)]
    scenes = [dict(id=f"S{i}", span=dict(start_ms=a, end_ms=b), event=f"event {i}",
                   evidence=f"visible action {i}") for i, (a, b) in enumerate(clips, 1)]
    evidence = Evidence([dict(offset_ms=0, duration_ms=45000, characters=[], dialogue=[], scenes=scenes,
                              shots=[dict(start_ms=0, end_ms=45000)])], [Span(0, 45000)])
    ranking = Ranking(highlights=[Pick(event_id=f"W0-S{i}", anchor_id=f"W0-S{i}", start_ms=a, end_ms=b)
                                  for i, (a, b) in enumerate(clips, 1)])
    reports = []
    for opt in (False, True):
        if opt:
            module = SimpleNamespace(Batch=batch.Batch)
            prefix.install(module, tmp_path)
            monkeypatch.setattr(batch, "Batch", module.Batch)
        worker = _worker(tmp_path / str(opt), ("highlight", "prefixed"), 2)
        worker.timeline = _timeline(45000)
        worker.pacing = worker.refinements = False
        worker.extra_reviews = 0
        monkeypatch.setattr(worker, "_aligned_cut", lambda c, *_: (c.span, c.span, 0))
        worker.stage("candidates", lambda: ranking)
        sent, encodes = [], []
        owner = threading.get_ident()
        prepared = threading.Event()

        def render(sources, timeline, span, path, *, variant):
            if variant == "prefixed":
                encodes.append((span, threading.get_ident() == owner))
            path.write_bytes(f"{variant}/{span}".encode())
            if variant == "prefixed":
                prepared.set()
            return path

        def post(url, *, content, **kwargs):
            assert threading.get_ident() == owner
            sent.append(b"".join(content))
            if opt and not blocked and len(sent) == 2:
                assert prepared.wait(4)
                assert not worker.store.ready_output(worker.job.id, "prefixed", 1)
            return _response(_verdict(str(len(sent))))

        monkeypatch.setattr(batch, "render", render)
        monkeypatch.setattr(httpx, "post", post)
        output = worker.select(evidence, worker.job.workdir)
        assert not worker.issues and len(sent) == worker.usage.snapshot()["review"]["requests"] == 2
        rows = sorted(output["highlights"], key=lambda row: -row["start_ms"])
        if changed:
            rows = rows[:1]
        assert worker.publish(dict(output, highlights=rows)) == 2 * len(rows)
        files = [worker.store.ready_output(worker.job.id, v, i).read_bytes()
                 for i in range(1, len(rows) + 1) for v in ("highlight", "prefixed")]
        if opt:
            stats = worker.timings["prefix_prepare"]
            assert stats["started"] == int(not blocked)
            assert stats["used"] == int(not changed and not blocked)
            assert stats["failed"] == int(blocked)
            assert encodes == ([(Span(*clips[1]), True), (Span(*clips[0]), True)] if blocked else
                               [(Span(*clips[0]), False), (Span(*clips[1]), True)])
        reports.append((sent, rows, files))
    assert reports[0] == reports[1]


def test_background_nvenc_failure_leaves_software_fallback_to_foreground(tmp_path):
    from workbench.prefix import render_prefix

    def native(*args, **kwargs):
        media._nvenc_fallback()
        pytest.fail("background must not stage a different encoder")

    with pytest.raises(RuntimeError):
        render_prefix(native, (Span(0, 1000),), tmp_path / "partial.mp4", "prefixed")
    media._nvenc_fallback()
