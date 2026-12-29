import pytest

from workbench.selection import compare_frames, overlap, recommend


def row(n, spans, score=80, **extra):
    return dict(ref=str(n), side="a", label=str(n), version="base", job=str(n),
                spans=spans, sha=str(n), score=score, marks=0, **extra)


def test_overlap_uses_actual_sources_and_does_not_double_count():
    a = [("a", 0, 1000, 0), ("a", 500, 1000, 1000)]
    assert overlap(a, [("b", 0, 1000, 0)]) == 0
    assert overlap(a, [("a", 500, 1500, 0)]) == pytest.approx(0.5)
    assert overlap(a, [("a", 0, 1000, 0)]) == 1
    assert overlap([], a) == 0


def test_ranking_and_related_versions_are_stable():
    a = row(1, [("a", 0, 1000, 0)], 82)
    b = row(2, [("a", 100, 1100, 0)], 92)
    other = row(3, [("b", 0, 1000, 0)], 77)
    flagged = dict(row(4, [], 100), marks=1)
    same = dict(row(5, [], 80), sha="2")
    h = dict(row(6, [], 90), side="b", version="highlight")
    p = dict(h, ref="7", sha="7", version="prefixed")
    unscored = row(8, [], None)
    rows = [a, b, other, flagged, same, h, p, unscored]
    result = recommend(rows, 5)
    assert result == recommend(rows[::-1], 5)
    assert result["picks"] == ["2", "6", "3"]
    items = {x["ref"]: x for x in result["items"]}
    assert items["1"]["similar"] == "2" and items["1"]["overlap"] == 90
    assert items["5"]["reason"] == "文件相同"
    assert items["7"]["reason"] == "同一高光的另一版本"
    assert len(items) == 8 and all("spans" not in x and "sha" not in x for x in items.values())
    assert recommend(rows, 1)["picks"] == ["2"]


def test_visual_match_aligns_on_source_time(monkeypatch):
    left = row(1, [("a", 500, 4500, 0)])
    right = row(2, [("a", 0, 4500, 0)])
    calls = []
    def grab(path, ms):
        calls.append((path, ms))
        return bytes(range(256))
    monkeypatch.setattr("workbench.selection.frame", grab)
    assert compare_frames(left, right, "left", "right")["matched"] == 3
    assert len(calls) == 6
    for (_, a), (_, b) in zip(calls[::2], calls[1::2]):
        assert b - a == 500
    monkeypatch.setattr("workbench.selection.frame", lambda *_: bytes(256))
    assert compare_frames(left, right, "left", "right")["usable"] == 0


def test_highlight_projects_cross_episode_cuts_onto_original_clock():
    from workbench.selection import high_info
    layout = dict(ends=[1000,3000], tracks=[dict(number=1,start=0,end=1000),
                                         dict(number=2,start=1000,end=3000)])
    pick = dict(quality_score=87, spans=[dict(start_ms=700,end_ms=1400),
                                        dict(start_ms=2000,end_ms=2400)])
    record = layout, {}, [pick], {"export/1/highlight":dict(sha256="ok",path="x")}
    spans, score, _, digest, _ = high_info(record, [{"sha256":"a"},{"sha256":"b"}],
                                           dict(label="1",variant="highlight"))
    assert spans == [("a",700,1000,0),("b",0,400,300),("b",1000,1400,700)]
    assert score == 87 and digest == "ok"


def test_marked_leader_does_not_hide_unmarked_alternative():
    spans = [("a", 0, 1000, 0)]
    result = recommend([dict(row(1, spans, 99), marks=1), row(2, spans, 75)], 1)
    assert result["picks"] == ["2"]
