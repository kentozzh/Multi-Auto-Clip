import pytest

from workbench.contracts import clean, eligible, fields, normalize, options, outcome
from workbench.intake import Gate, draft


def plan(n=4):
    return draft("剧", 0, [f"EP{i}.mp4" for i in range(n)])


def test_protocol():
    p = plan()
    a = options(p, True, True, 2, ["prefixed", "highlight"], "together", {"together"})
    assert a["max_files"] == 10 and a["mode"] == "together"
    assert fields("a", p, a, False)["strategy_version"] == "enhanced-1"
    assert fields("b", p, a, False)["first_index"] == "0"
    assert (
        options(plan(15), True, True, 15, ["highlight", "prefixed"])["max_files"] == 69
    )
    for args in [
        (False, False, 1, []),
        (True, True, 0, ["highlight"]),
        (True, True, 1, ["x"]),
        (False, True, 2, ["highlight", "highlight"]),
        (True, True, 1, ["highlight"], "together"),
    ]:
        with pytest.raises(Gate):
            options(p, *args)
    with pytest.raises(Gate):
        options(plan(1), True, True, 1, ["highlight"])
    assert options(plan(1), False, True, 1, ["highlight"])["max_files"] == 1


def test_a():
    p = plan(2)
    d = {
        "batch_id": "bat",
        "pipeline": "enhanced-1",
        "editing_strategy": "enhanced",
        "total": 1,
        "first_episode": 0,
        "last_episode": 1,
        "status": "succeeded",
        "jobs": [
            {
                "job_id": "job",
                "first_episode": 0,
                "last_episode": 1,
                "status": "succeeded",
                "download_url": "/jobs/job/artifacts/clip.mp4",
                "enhancement": {
                    "outcome": "fallback",
                    "reason": "required",
                    "fallback_reason": "event_insufficient",
                    "delivered_episode_count": 2,
                },
            }
        ],
    }
    args = options(p, True, False, 1, [])
    r = normalize("a", "bat", d, p, args)
    assert r["ready"] == 1 and r["items"][0]["outcome"] == "fallback"
    assert r["items"][0]["reason"] == "event_insufficient"
    assert r["items"][0]["selection"] == "required"
    assert r["items"][0]["used_count"] == 2
    assert outcome([{"state": "done", "live": r}]) == "全部交付"
    d["jobs"][0]["status"] = "no_suitable_clip"
    r = normalize("a", "bat", {**d, "status": "failed"}, p, args)
    assert (
        r["empty"] == 1
        and r["ready"] == 0
        and outcome([{"state": "done", "live": r}]) == "无合适成片"
    )
    for wrong in [
        {"pipeline": "original"},
        {"first_episode": 1},
        {"jobs": []},
        {"batch_id": "wrong"},
    ]:
        with pytest.raises(Gate):
            normalize("a", "bat", {**d, **wrong}, p, args)


def test_b():
    p = plan()

    def entry(rank):
        return {
            "rank": rank,
            "review": {"comment": "复核通过", "opening": 5, "beats": {"other": 1}},
            "outputs": {
                v: {
                    "state": "ready",
                    "download_path": f"/episodes/job/outputs/{rank}/{v}",
                }
                for v in ("highlight", "prefixed")
            },
        }

    d = {
        "id": "bat",
        "job_id": "job",
        "first_index": 0,
        "sources": [e["name"] for e in p["episodes"]],
        "highlight_count": 19,
        "variants": ["prefixed", "highlight"],
        "highlights": [entry(i) for i in range(1, 6)],
        "state": "partial",
        "issues": ["窗口 1-3 秒分析失败"],
    }
    d["highlights"][2]["outputs"]["prefixed"] = {"state": "failed"}
    args = options(p, False, True, 19, d["variants"])
    r = normalize("b", "bat", d, p, args)
    assert r["items"][0]["review"] == "复核通过"
    assert (r["ready"], r["selected"], r["target"], r["expected"]) == (9, 5, 19, 10)
    assert outcome([{"state": "done", "live": r}]) == "部分交付"
    d["highlights"][2] = entry(3)
    args = options(p, False, True, 5, d["variants"])
    d["highlight_count"] = 5
    assert (
        outcome([{"state": "done", "live": normalize("b", "bat", d, p, args)}])
        == "部分交付"
    )
    d["highlights"][0]["outputs"]["highlight"]["download_path"] = (
        "/episodes/other/outputs/1/highlight"
    )
    with pytest.raises(Gate):
        normalize("b", "bat", d, p, args)
    assert "secret" not in clean("error https://example.com?key=secret")
    assert "local" not in clean(r"C:\local\hidden")


def test_release():
    a = {"state": "active", "live": {}, "started": 1}
    assert not eligible("sequential", a, 901)
    assert not eligible("staggered", a, 2)
    assert eligible("staggered", a, 1000)
    assert eligible("together", a, 2)
    assert eligible("staggered", {**a, "live": {"ready": 1}}, 3)
    for state in ("blocked", "done", "paused"):
        assert eligible("sequential", {"state": state}, 4)
    assert not eligible("sequential", {"state": "unknown"}, 10000)
