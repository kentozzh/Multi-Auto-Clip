import io

import pytest

from workbench.intake import (
    Gate,
    Limited,
    count,
    draft,
    meta,
    publish,
    read_sheet,
    receive,
    stamp,
    urls,
    valid,
)


def test_ranges_errors_and_names():
    assert [count(i) for i in (1, 4, 15, 30, 200)] == [0, 6, 39, 84, 594]
    plan = draft("剧", 0, ["a02.mp4", "a01.mov"])
    assert [r["name"] for r in plan["episodes"]] == ["a01.mov", "a02.mp4"]
    assert meta(plan) == {
        "episodes": [
            {"episode_index": i, "file_index": i, "episode_id": f"ep-{i}"}
            for i in range(2)
        ]
    }
    with pytest.raises(Gate):
        draft("剧", 0, ["a02.mp4", "a04.mp4"])
    for bad in ([], ["x.mov"] * 201, ["../a.mp4"], ["a.ts"], ["a.mp4:xx.mp4"]):
        with pytest.raises(Gate):
            draft("剧", 1, bad)
    with pytest.raises(Gate):
        draft("剧", 2**53 - 1, ["a0.mp4", "a1.mov"])
    assert (
        draft("剧", 1, ["a02.mp4", "a01.mov"], manual=True)["episodes"][0]["name"]
        == "a02.mp4"
    )


def test_master(tmp_path, monkeypatch):
    monkeypatch.setattr("workbench.intake.probe", lambda *_: 601.25)
    raw = b"0000ftyp" + bytes(20)
    plan = draft("剧", 0, ["a02.mp4", "a01.mov"])
    for i in (0, 1):
        with pytest.raises(Gate):
            receive(tmp_path, i, [raw], len(raw) + 1)
        assert not (tmp_path / f"{i}.media").exists()
        receive(tmp_path, i, [raw], len(raw))
    final = publish(tmp_path, plan)
    assert valid(final) == ["A 第 1 集与第 0 集内容相同"]
    assert len(final["warnings"]) == 2 and final["bytes"] == 2 * len(raw)
    assert final["fingerprint"] == stamp(final["episodes"])
    with pytest.raises(Gate):
        receive(tmp_path, 0, [b"xxx"], 3)
    assert (tmp_path / "0.media").read_bytes() == raw
    with pytest.raises(Gate):
        receive(tmp_path, 2, [raw], 0)
    assert valid(draft("a", 0, ["a.mp4"]))


def test_signed_links_and_sheet():
    import xlsxwriter

    link = "https://example.org/a?dont=leak"
    for bad in [link + "\n" + link, "https://u:p@example.org/a", "file:///temp"]:
        with pytest.raises(Gate):
            urls("剧", 1, bad)
    plan, items = urls("剧", 0, link + "\n\nhttps://example.org/b.mov")
    assert (
        items[0] == link
        and "dont" not in str(plan)
        and plan["episodes"][0]["name"] == "EP00.mp4"
    )
    out = io.BytesIO()
    with xlsxwriter.Workbook(out, {"in_memory": True}) as book:
        s = book.add_worksheet()
        for n, row in enumerate(
            [
                ["短剧名", "短剧集号", "video_url"],
                ["剧", 1, link],
                ["错", 2, "http://a"],
                ["错", 4, link],
                ["剧", 0, "http://a"],
                ["单", 1, link],
            ]
        ):
            s.write_row(n, 0, row)
    groups, errors = read_sheet(out.getvalue())
    assert len(errors) == 1 and len(groups) == 2
    assert groups[0][0]["episodes"][0]["name"] == "剧 - EP00.mp4"
    assert "dont" not in str(errors)


def test_limiter():
    x = Limited()
    for t in range(6):
        x.retry(t, 10_000_000)
    assert x.limit == 6_400_000
    x.tick(304)
    assert x.limit == 6_400_000
    x.tick(305)
    assert x.limit == 8_000_000
    x.retry(400, 7_000_000)
    x.tick(605)
    assert x.limit == 8_000_000
    x.tick(700)
    assert x.limit is None and x.retries == 7
    for speed, expected in [(900000, None), (1100000, 1000000)]:
        y = Limited()
        for i in range(3):
            y.retry(i, speed)
        assert y.limit == expected
