import pytest
from fastapi.testclient import TestClient

from workbench.web import create

from .test_control import fixture, ok


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr("workbench.intake.probe", lambda *_: 30.0)
    c, _ = fixture(tmp_path, ok)
    app = create(c, tmp_path / "output", 8100)
    with TestClient(
        app, base_url="http://127.0.0.1:8100", headers={"x-workbench": "1"}
    ) as api:
        yield api, c


def test_draft_reports_same_storage_prices_as_scheduler(desk):
    from workbench.resources import estimate

    _, view = sealed_series(desk[0])
    price, plan = view["disk"], view["plan"]
    choice = dict(total=3, sides=["a","b"], variants=["highlight","prefixed"], target=9, max_files=21)
    preview = price["base"] + 2*price["side"] + 3*price["enhanced"] + 9*(price["highlight"]+price["prefixed"])
    assert preview == estimate(plan, choice)
    assert preview == 10 * 2**30 + 4*plan["bytes"] + 2580_000_000


def test_preview(desk):
    api, c = desk
    assert (
        api.post(
            "/api/new", json={}, headers={"origin": "https://example.com"}
        ).status_code
        == 403
    )
    key = api.post(
        "/api/new", json={"title": "剧", "first": 0, "names": ["ep1.mp4", "ep0.mp4"]}
    ).json()["id"]
    assert api.post(f"/api/{key}/seal").status_code == 422
    for i in range(2):
        assert api.put(
            f"/api/{key}/episode/{i}", content=b"0000ftyp" + bytes([i])
        ).is_success
    assert api.post(f"/api/{key}/seal").is_success
    assert not c.db.view(key)["choice"]
    data = {
        "fingerprint": c.db.view(key)["plan"]["fingerprint"],
        "a": True,
        "b": True,
        "target": 1,
        "variants": ["highlight", "prefixed"],
        "paid": True,
    }
    for _ in range(2):
        assert api.post(f"/api/{key}/confirm", json=data).is_success
    assert len(c.db.view(key)["attempts"]) == 2
    assert api.put(f"/api/{key}/episode/0", content=b"0000ftyp").status_code == 422
    assert api.get(f"/api/task/{key}").json()["choice"]["max_files"] == 3


def test_refresh_terminal_does_not_lose_usage(desk, monkeypatch):
    api, c = desk
    key = c.db.keys()[0]
    for i in range(4):
        c.step(100 + 30 * i)
    before = c.db.view(key)["latest"]
    assert before[0]["live"]["history"]["x"]["usage"]["api_calls"] == 2

    def unavailable(*args):
        raise OSError()

    monkeypatch.setattr("workbench.control.history", unavailable)
    after = api.post(f"/api/{key}/refresh").json()["latest"]
    assert after[0]["live"]["history_pending"]
    assert after[0]["live"]["history"] == before[0]["live"]["history"]
    for a, b in zip(before, after, strict=True):
        assert (a["batch"], a["finished"]) == (b["batch"], b["finished"])
    assert sum(e["type"] == "sending" for e in c.db.events(key)) == 2


def test_repaired_upload_retains_both_fingerprints(desk, tmp_path):
    from .test_tail import sample
    from workbench.intake import checksum

    api, c = desk
    raw = sample(tmp_path / "source.mp4")
    key = api.post("/api/new", json={"title": "剧", "names": ["1.mp4"]}).json()["id"]
    receipt = api.put(f"/api/{key}/episode/1", content=raw).json()
    plan = api.post(f"/api/{key}/seal").json()["plan"]
    ep, = plan["episodes"]
    assert receipt["original_sha256"] == ep["original_sha256"] == checksum(tmp_path / "source.mp4")
    assert ep["sha256"] == checksum(c.db.sources / key / "1.media") != ep["original_sha256"]
    assert ep["original_size"] == len(raw)
    assert plan["warnings"]


def test_seal_rejects_swapped_upload(desk):
    api, c = desk
    key = api.post("/api/new", json={"title": "剧", "names": ["1.mp4"]}).json()["id"]
    url = f"/api/{key}/episode/1"
    assert api.put(url, content=b"0000ftyp1").is_success
    path = c.db.sources / key / "1.media"
    path.rename(path.with_suffix(".old"))
    path.write_bytes(b"0000ftyp2")
    assert api.post(f"/api/{key}/seal").status_code == 422
    assert not c.db.view(key)["sealed"]
    assert not c.db.view(key)["attempts"]
    assert api.get(f"/api/task/{key}").json()["received"] == []
    assert api.put(url, content=b"0000ftyp1").is_success
    assert api.post(f"/api/{key}/seal").is_success
    assert any(p.read_bytes() == b"0000ftyp2" for p in path.parent.glob("*.orphan"))


def test_incomplete_upload_not_republished(desk):
    api, c = desk
    key = api.post("/api/new", json={"title": "剧", "names": ["1.mp4"]}).json()["id"]
    p = c.db.sources / key / "1.media"
    p.write_bytes(b"0000ftyp1")
    assert api.post(f"/api/{key}/seal").status_code == 422
    assert api.get(f"/api/task/{key}").json()["received"] == []
    assert api.put(f"/api/{key}/episode/1", content=b"0000ftyp2").is_success
    assert api.post(f"/api/{key}/seal").is_success
    assert any(f.read_bytes() == b"0000ftyp1" for f in p.parent.glob("*.orphan"))


def sealed_series(api):
    key = api.post("/api/new", json={"title": "剧", "names": ["1.mp4", "2.mp4", "3.mp4"]}).json()["id"]
    for i in (1, 2, 3):
        assert api.put(f"/api/{key}/episode/{i}", content=b"0000ftyp" + bytes([i])).is_success
    view = api.post(f"/api/{key}/seal").json()
    return key, view


@pytest.mark.parametrize("a,b,mode,want", [
    (True, True, None, "staggered"),
    (True, True, "sequential", "sequential"),
    (True, False, None, "sequential"),
    (False, True, None, "sequential"),
])
def test_stagger_default_only_for_new_dual_tasks(desk, a, b, mode, want):
    api, c = desk
    old = c.db.keys()[0]
    c.enable_staggered()
    assert api.get("/api/services").json()["mode"] == "staggered"
    assert c.db.view(old)["choice"]["mode"] == "sequential"
    key, view = sealed_series(api)
    assert view["modes"] == ["staggered", "sequential"]
    data = dict(a=a, b=b, paid=True, fingerprint=view["plan"]["fingerprint"])
    if mode:
        data["mode"] = mode
    url = f"/api/{key}/confirm"
    assert api.post(url, json=dict(data, mode="together")).status_code == 422
    assert api.post(url, json=data).json()["choice"]["mode"] == want
    assert api.post(url, json=data).json()["choice"]["mode"] == want
    assert len(c.db.view(key)["attempts"]) == int(a) + int(b)


@pytest.mark.parametrize("variants,mode,want", [
    (["highlight", "prefixed"], None, "relay"),
    (["highlight"], None, "staggered"),
    (["prefixed"], None, "staggered"),
    (["highlight", "prefixed"], "staggered", "staggered"),
    (["highlight", "prefixed"], "sequential", "sequential"),
])
def test_relay_default_respects_outputs_and_existing_choice(desk, variants, mode, want):
    api, c = desk
    old = c.db.keys()[0]
    c.enable_staggered(relay=True)
    assert api.get("/api/services").json()["mode"] == "relay"
    assert c.db.view(old)["choice"]["mode"] == "sequential"
    key, view = sealed_series(api)
    assert view["modes"] == ["relay", "staggered", "sequential"]
    assert c.schedules({"episodes": [1, 2]})[0] == "sequential"
    data = dict(a=True, b=True, paid=True, fingerprint=view["plan"]["fingerprint"], variants=variants)
    url = f"/api/{key}/confirm"
    if len(variants) < 2:
        assert api.post(url, json=dict(data, mode="relay")).status_code == 422
    assert api.post(url, json=dict(data, mode=mode)).json()["choice"]["mode"] == want
    assert api.post(url, json=data).json()["choice"]["mode"] == want
    assert len(c.db.view(key)["attempts"]) == 2


def test_stagger_manual_choice_and_explicit_single_branch_guard(desk):
    api, c = desk
    c.enable_staggered(default=False)
    key, view = sealed_series(api)
    assert view["modes"] == ["sequential", "staggered"]
    data = dict(a=True, b=False, paid=True, fingerprint=view["plan"]["fingerprint"], mode="staggered")
    url = f"/api/{key}/confirm"
    assert api.post(url, json=data).status_code == 422
    assert api.post(url, json=dict(data, b=True)).json()["choice"]["mode"] == "staggered"
    assert api.post(url, json=dict(data, b=True, mode="sequential")).status_code == 422
