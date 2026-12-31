"""Desk-specific quality fixes, using the native retry and editorial policies."""
import json
from fractions import Fraction
from types import SimpleNamespace as NS

import pytest
from clipper import batch, media
from clipper.media import Span
from clipper.pacing import Edit
from clipper.selection import Shortlist
from clipper.timeline import Timeline, Track
from workbench import prefix


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(batch, "Batch", batch.Batch)
    prefix.install(batch, tmp_path, background=False)
    job = NS(sources=[], source=tmp_path / "source.mp4", variants=["highlight"], id="test")
    return lambda model: batch.Batch(job, None, model)


def test_shortlist_truncation_reduces_only_output_request(desk):
    calls = []

    class Provider:
        def ask(self, prompt, media, schema):
            calls.append(prompt)
            if len(calls) < 3:
                raise json.JSONDecodeError("Shortlist exceeded max_tokens=8192", "", 0)
            return Shortlist(highlights=[], shortage_reason="none")

    body = "DISTINCT drama events, strongest first. For the first 39 picks, prefer scenes.\n[117]"
    result = desk(Provider()).guarded.ask("Return an ordered shortlist of 117 " + body, [], Shortlist)
    assert result.shortage_reason == "none"
    assert len(calls) == 3 and all(x.endswith("\n[117]") for x in calls)
    limits = [int(x.split()[5]) for x in calls]
    assert limits[0] == 117 and 39 <= limits[1] < 80 and 0 < limits[2] < limits[1]
    assert f"first {limits[2]} picks" in calls[2]


def test_invalid_json_keeps_nomination_size(desk):
    calls = []

    class Provider:
        def ask(self, prompt, media, schema):
            calls.append(prompt)
            if len(calls) == 1:
                raise json.JSONDecodeError("bad json", "", 0)
            return Shortlist(highlights=[])

    desk(Provider()).guarded.ask("Return an ordered shortlist of 88 DISTINCT events", [], Shortlist)
    assert calls[0] == calls[1]


def test_exhausted_truncation_uses_native_reserve_nomination(desk):
    from clipper.selection import Alternates, Evidence
    from clipper.runner import _RequestFailed
    from clipper.narrative import Story
    calls = []

    class Provider:
        def ask(self, prompt, media, schema):
            calls.append(schema)
            if schema is Alternates:
                return Alternates(event_ids=["W0-S1", "W0-S1", "bogus"])
            raise json.JSONDecodeError("Shortlist exceeded max_tokens=8192", "", 0)

    ev = Evidence([dict(offset_ms=0, shots=[], dialogue=[], scenes=[
        dict(span=dict(start_ms=1000, end_ms=6000), event="Challenge", evidence="Action")
    ])], [Span(0, 10000)])
    worker = desk(Provider())
    worker.store = NS(checkpoint=lambda *a: None, record=lambda *a: None)
    worker.job.highlight_count = 2
    ranking = worker.stage("candidates", lambda: ev.plan(2, [], worker.guarded))
    assert not ranking.highlights
    picks = list(worker.proposals(ev, ranking))
    assert [p.event_id for p in picks] == ["W0-S1"]
    assert calls == [Shortlist]*3 + [Alternates]
    with pytest.raises(_RequestFailed):
        worker.stage("narrative/0", lambda: worker.guarded.ask("story", [], Story))


def tracks():
    return Timeline(tracks=[Track(number=i+1, start=i*10000, end=(i+1)*10000, audio=True,
                                  origin=0, width=720, height=1280) for i in range(2)],
                    ends=[10000, 20000], subtitles=[], issues=[])


def test_empty_episode_remnant_drops_only_unprotected_invisible_handle(desk, monkeypatch):
    worker = desk(object())
    worker.sources = ["one", "two"]
    worker.timeline = tracks()
    monkeypatch.setattr(media, "_read_timeline", lambda path: NS(frames=(Fraction(0), Fraction(249, 25))))
    monkeypatch.setattr(batch, "align", lambda c, *args: c.span)
    monkeypatch.setattr(worker, "_refine", lambda aligned, c: (aligned, 0))
    c = NS(span=Span(9987, 18000), core=Span(10500, 16800), required=None)
    e = NS(turns=[])
    assert worker._aligned_cut(c, False, e)[1] == Span(10000, 18000)
    e.turns = [(Span(9760, 10300), "person", "reply")]
    assert worker._aligned_cut(c, False, e)[1] == c.span
    e.turns = []
    c.span = Span(9960, 18000)
    assert worker._aligned_cut(c, False, e)[1] == c.span


def test_invisible_visual_anchor_realigns_but_never_crosses_a_line(desk, monkeypatch):
    from workbench.highlight import frame_start
    from workbench.prefix import touches_opening
    monkeypatch.setattr(media, "_read_timeline", lambda path: NS(frames=(Fraction(249, 25),)))
    timeline = tracks()
    span = Span(9987, 18000)
    c = NS(span=span, core=span, required=None, pick=NS(anchor_id="scene"), events=["scene"])
    evidence = NS(turns=[])
    def corrected():
        return frame_start(timeline, ["one", "two"], span, c, evidence)
    assert corrected() == Span(10000, 18000)
    assert touches_opening(timeline, corrected().start_ms)
    c.required = span
    assert corrected() == span
    c.required = None
    c.pick.anchor_id = "dialogue"
    assert corrected() == span
    c.pick.anchor_id = "scene"
    c.core = Span(9987, 10000)
    assert corrected() == span


def test_audio_repair_uses_verified_pause_within_existing_retry(desk, monkeypatch):
    worker = desk(object())
    worker.timeline = tracks()
    worker.sources = ["one", "two"]
    verdict = NS(audio_issue=NS(position="end", source="speech"), rejection_reasons=["abrupt_audio"])
    old, proposed = Edit((Span(0, 6000),)), Span(0, 8300)
    e = NS(turns=[(Span(5450, 6500), "a", "this sentence finishes")], shots=set())
    from clipper import speech
    monkeypatch.setattr(speech, "_audio", lambda *a: bytes(a[-1]*64))
    monkeypatch.setattr(speech, "_speech", lambda *a: [Span(5420, 6600), Span(7300, 9100)])
    monkeypatch.setattr(speech, "_detector", lambda: None)
    point = worker._quieter_end(verdict, old, proposed, e)
    assert point is not None and 6760 <= point <= 7140
    e.turns.append((Span(6500, 8500), "b", "next sentence"))
    assert worker._quieter_end(verdict, old, proposed, e) is None
    e.turns.pop()
    verdict.rejection_reasons.append("misleading")
    assert worker._quieter_end(verdict, old, proposed, e) is None


def test_music_retry_requires_a_verified_release_and_no_dialogue(desk, monkeypatch):
    from clipper import speech, end_audio
    worker = desk(object())
    worker.timeline = tracks()
    worker.sources = ["one", "two"]
    verdict = NS(audio_issue=NS(position="end", source="music"), rejection_reasons=["abrupt_audio"])
    old, proposed = Edit((Span(0, 6000),)), Span(0, 8300)
    e = NS(turns=[], shots=set())
    monkeypatch.setattr(end_audio, "repair_bed_end", lambda *a: None)
    monkeypatch.setattr(speech, "_audio", lambda *a: bytes(a[-1]*64))
    monkeypatch.setattr(speech, "_speech", lambda *a: [])
    monkeypatch.setattr(speech, "_detector", lambda: None)
    monkeypatch.setattr(end_audio, "preview_fade_ms", lambda *a, **kw: 120)
    assert worker._quieter_end(verdict, old, proposed, e) is None
    monkeypatch.setattr(end_audio, "preview_fade_ms", lambda *a, **kw: 480)
    assert worker._quieter_end(verdict, old, proposed, e) == 6640
    e.turns.append((Span(6400, 8700), "person", "the reply continues"))
    assert worker._quieter_end(verdict, old, proposed, e) is None


def test_only_sent_reductions_are_counted(desk):
    from clipper.runner import _RequestFailed

    class Provider:
        def ask(self, prompt, media, schema):
            raise json.JSONDecodeError("Shortlist exceeded max_tokens=8192", "", 0)

    worker = desk(Provider())
    with pytest.raises(_RequestFailed):
        worker.guarded.ask("Return an ordered shortlist of 200 DISTINCT events", [], Shortlist)
    assert worker.timings["shortlist_reductions"] == [64, 32]


def dialogue_scene():
    from clipper.selection import Evidence
    scene = dict(span=dict(start_ms=7000, end_ms=49000), event="Conflict", evidence="A reply")
    lines = [dict(span=dict(start_ms=start, end_ms=start+4000), speaker=speaker, text="dialogue")
             for start, speaker in [(8500, "A"), (18000, "B"), (25000, "A"), (32000, "B")]]
    return Evidence([dict(offset_ms=0, shots=[], dialogue=lines, scenes=[scene])], [Span(0, 50000)])


def test_later_dialogue_uses_separate_turns_and_protects_the_reply():
    from workbench.highlight import later_exchange
    timeline = Timeline(tracks=[Track(number=1, start=0, end=50000, audio=True, origin=0,
                                      width=720, height=1280)], ends=[50000], subtitles=[], issues=[])
    evidence = dialogue_scene()
    c = later_exchange("W0-S1", evidence, timeline, 15000)
    assert c.span.start_ms >= 15000 and c.required == Span(18000, 36000)
    evidence.speakers["W0-D3"] = "B"
    assert later_exchange("W0-S1", evidence, timeline, 15000) is None


def test_hold_only_on_verified_picture_after_visual_anchor(desk, monkeypatch, tmp_path):
    worker = desk(object())
    worker.sources = ["one", "two"]
    worker.timeline = tracks()
    cut = Span(0, 9000)
    edit = Edit((cut,))
    qc = dict(checked=True, kind="hard_cut", warnings=["possible_short_last_shot"],
              short_tail_frames=2, short_tail_ms=83, short_tail_transition="cut")
    candidate = NS(events=["s"], pick=NS(anchor_id="s"), required=None, core=Span(0, 8800))
    evidence = NS(turns=[])
    prepared = batch._Preview("old", candidate, cut, cut, edit, 0, tmp_path/"old.mp4")
    monkeypatch.setattr(type(worker).__bases__[1], "_check_preview", lambda *args: (edit, prepared, qc))
    monkeypatch.setattr(batch, "proposed_hold", lambda *args: 83)
    monkeypatch.setattr(batch, "inspect_tail", lambda path: dict(checked=True, kind="clean", warnings=[]))
    monkeypatch.setattr(worker, "_render_preview", lambda *args: None)
    def check():
        return worker._check_preview(candidate, edit, tmp_path, evidence, None, cut, cut, True)
    fixed, preview, after = check()
    assert fixed.tail_hold_ms == 83 and fixed.spans == edit.spans
    assert after["kind"] == "clean" and preview.key == batch._review_key(candidate, fixed)
    assert preview.key != prepared.key and preview.media is None
    evidence.turns.append((Span(8800, 9100), "a", "next line"))
    assert check()[0] == edit
    evidence.turns.clear()
    candidate.core = cut
    assert check()[0] == edit


def test_opening_overlap_is_skipped_before_encoding_the_preview(desk, monkeypatch):
    worker = desk(object())
    worker.job.variants.append("prefixed")
    worker.timeline = tracks()
    edit = Edit((Span(10000, 18000),))
    monkeypatch.setattr(type(worker).__bases__[1], "_check_preview",
                        lambda *a: pytest.fail("should not render an ineligible opening"))
    with pytest.raises(prefix._OpeningOverlap):
        worker._check_preview(None, edit, None, None, None, None, None, True)


def test_full_selection_only_uses_already_nominated_reserves(desk, monkeypatch):
    worker = desk(object())
    worker.sources = ["one", "two", "three"]
    worker.job.highlight_count = 1
    worker.timeline = tracks()
    worker.extra_reviews = 2
    original = type(worker).__bases__[1]
    def proposals(self, *args):
        self.timings["recovery"] = {"window_reserves": ["a", "b"]}
        yield "a"
        yield "b"
        pytest.fail("must not request the next paid pool")
    monkeypatch.setattr(original, "proposals", proposals)
    def native(self, *args):
        assert next(self.proposals(None, NS(highlights=[]))) == "a"
        return dict(highlights=[dict(quality_score=80, event_ids=["a"])], issues=[], contenders=dict(attempts=0),
                    duplicate_events=[])
    monkeypatch.setattr(original, "_select", native)
    seen = []
    def improve(e, t, pending, rows, budget, *args, **kwargs):
        seen.extend(pending)
        return dict(attempts=0)
    monkeypatch.setattr("clipper.contenders.improve", improve)
    worker._select(None, None)
    assert seen == ["b"]


@pytest.mark.parametrize("score,labels,remaining,expected", [
    (79, [], 1, 1), (81, ["check"], 1, 1), (81, [], 0, 1), (81, [], 1, 2)])
def test_only_independently_reviewed_strong_supplements(desk, monkeypatch, score, labels, remaining, expected):
    from workbench import highlight
    worker = desk(object())
    worker.job.highlight_count = 2
    worker.sources = ["one", "two", "three"]
    worker.timeline = tracks()
    old = dict(event_ids=["original"], quality_score=80)
    def native(self, *args):
        self.opening_events = {"W0-S1": None}
        self.nominations = 6-remaining
        return dict(highlights=[old], issues=[], shortage_reason="short", duplicate_events=[])
    monkeypatch.setattr(type(worker).__bases__[1], "_select", native)
    monkeypatch.setattr(highlight, "later_exchange", lambda *args: NS(events=["W0-S1"]))
    calls = []
    def review(candidate, *args, **kwargs):
        calls.append(kwargs["optional"])
        return dict(event_ids=candidate.events, labels=labels, tail_check={"checked":True},
                    review=dict(opening=5, conflict=4, ending=4, requires_backstory=False),
                    start_ms=16000, end_ms=36000)
    monkeypatch.setattr(worker, "_screen_pick", review)
    monkeypatch.setattr("clipper.selection.order_highlights",
                        lambda items, **kwargs: [dict(items[0], quality_score=score)])
    result = worker._select(dialogue_scene(), None)
    assert calls == [True]*remaining
    assert len(result["highlights"]) == expected and old in result["highlights"]
    assert bool(result["shortage_reason"]) == (expected < 2)
