from workbench.contracts import eligible
from workbench.resources import Capacity, estimate, read_modes

from .test_control import fixture, ok


def test_concurrent_approval_and_restart(tmp_path):
    import httpx

    from workbench.control import Coordinator
    from workbench.ledger import Ledger

    submitted = []

    def route(req):
        if req.url.path == "/batches":
            submitted.append(req.url.host)
        if req.url.path == "/batches/a":
            v = ok(req).json()
            v.update(status="running")
            return httpx.Response(200, json=v)
        return ok(req)

    for mode in ("staggered", "together"):
        submitted.clear()
        c, key = fixture(tmp_path / mode, route)
        with c.db.tx() as db:
            db.execute(
                "UPDATE series SET choice=json_set(choice,'$.mode',?) WHERE id=?",
                (mode, key),
            )
        c.step(1)
        assert submitted == []
        c.modes = lambda p: ("together", "staggered")
        c.step(20)
        assert submitted == (["a"] if mode == "staggered" else ["a", "b"])
        restored = Coordinator(Ledger(tmp_path / mode), c.clients, c.bindings, c.admit)
        restored.modes = c.modes
        restored.db.recover()
        restored.step(30)
        restored.step(60)
        assert submitted == ["a", "b"]
        assert all(a["attempt"] == 1 for a in restored.db.view(key)["latest"])


def test_pressure_and_limits(tmp_path):
    plan = {"bytes": 1_000_000}
    choice = {"mode": "sequential", "max_files": 2, "sides": ["a", "b"]}
    room = {
        "ram": 16500,
        "vram": 6000,
        "disk": 15000,
        "gpu": 12,
        "cpu": 25,
        "nvenc": 5,
        "nvdec": 12,
    }
    gate = Capacity(lambda: room.copy())
    assert estimate(plan, choice) > 10 * 2**30
    assert gate("a", plan, choice) is None
    for k, pressure in (
        ("ram", 2000),
        ("vram", 1500),
        ("disk", 10500),
        ("gpu", 99),
        ("cpu", 99),
        ("nvenc", 99),
        ("nvdec", 98),
    ):
        assert Capacity(lambda k=k, pressure=pressure: dict(room, **{k: pressure}))(
            "b", plan, {**choice, "mode": "together"}
        )
    assert Capacity(lambda: dict(room, vram=None))("a", plan, choice)
    assert gate("b", plan, dict(choice, mode="together")) is None
    assert read_modes(tmp_path, {"a": "a", "b": "b"}, "fp") == ()


def test_restart_keeps_stagger_timeout_and_never_repeats(tmp_path):
    c, key = fixture(tmp_path, ok)
    r = c.db.view(key)
    a = r["latest"][0]
    assert eligible("staggered", dict(a, state="active"), a["started"] + 900)
    assert not eligible("staggered", dict(a, state="active"), a["started"] + 899)
    assert eligible("sequential", dict(a, state="resource"), a["started"])
    assert not eligible("together", dict(a, state="unknown"), a["started"])
    c.admit = lambda side, *_: "GPU" if side == "a" else None
    c.step(1)
    r = c.db.view(key)
    assert [v["state"] for v in r["latest"]] == ["resource", "active"]
    assert c.db.events(key)[-1]["type"] == "local_distribution"


def test_binding_and_scope(tmp_path):
    import json

    path = tmp_path / "schedules.json"
    path.write_text(
        json.dumps(
            {
                "bindings": {"a": "a", "b": "b"},
                "fingerprint": "fp",
                "modes": ["staggered"],
                "trial": True,
            }
        )
    )
    assert read_modes(tmp_path, {"a": "a", "b": "b"}, "fp") == ("staggered",)
    assert read_modes(tmp_path, {"a": "a", "b": "b"}, "changed") == ()
    assert read_modes(tmp_path, {"a": "different", "b": "b"}, "fp") == ()
    path.write_text("invalid")
    assert read_modes(tmp_path, {"a": "a", "b": "b"}, "fp") == ()


def test_first_clip_required_even_after_timeout_and_low_memory_falls_back(tmp_path):
    import httpx

    sent = []
    status = ["running", False]

    def route(req):
        if req.url.path == "/batches":
            sent.append(req.url.host)
        if req.url.path == "/batches/a":
            data = ok(req).json()
            data["status"] = status[0]
            if not status[1]:
                data["jobs"][0].update(status="running", download_url=None)
            return httpx.Response(200, json=data)
        return ok(req)

    c, key = fixture(tmp_path, route)
    c.enable_staggered()
    with c.db.tx() as db:
        db.execute("UPDATE series SET choice=json_set(choice,'$.mode','staggered')")
    room = dict(ram=10000, vram=3500, disk=28000, cpu=20, gpu=0, nvenc=0, nvdec=0)
    c.admit = Capacity(lambda: room.copy())
    c.step(1)
    assert sent == ["a"]
    now = c.db.view(key)["latest"][0]["started"] + 1000
    c.step(now)
    assert sent == ["a"]
    assert c.db.view(key)["latest"][1]["state"] == "delayed"
    status[1] = True
    c.step(now + 20)
    assert c.db.view(key)["latest"][1]["state"] == "resource"
    assert c.admit.last["parallel"]
    status[0] = "succeeded"
    c.step(now + 40)
    assert sent == ["a", "b"]
    assert not c.admit.last["parallel"]


def test_stagger_waits_for_a_admission_and_releases_once_on_first_ready(tmp_path):
    import httpx

    sent = []

    def route(req):
        if req.url.path == "/batches":
            sent.append(req.url.host)
        if req.url.path == "/batches/a":
            return httpx.Response(200, json=dict(ok(req).json(), status="running"))
        return ok(req)

    c, key = fixture(tmp_path, route)
    c.enable_staggered()
    with c.db.tx() as db:
        db.execute("UPDATE series SET choice=json_set(choice,'$.mode','staggered')")
    c.admit = lambda side, *_: "GPU" if side == "a" else None
    c.step(1)
    assert sent == []
    c.admit = lambda *_: None
    c.step(22)
    assert sent == ["a"]
    c.step(30)
    assert [a["state"] for a in c.db.view(key)["latest"]] == ["active", "active"]
    c.step(50)
    assert sent == ["a", "b"]


def test_unknown_highlight_receipt_survives_restart_without_duplicate_submission(tmp_path):
    import httpx
    from workbench.control import Coordinator
    from workbench.ledger import Ledger

    sent = []

    def route(req):
        if req.url.path == "/batches":
            sent.append(req.url.host)
            if req.url.host == "b":
                raise httpx.ReadTimeout("lost")
        if req.url.path == "/batches/a":
            return httpx.Response(200, json=dict(ok(req).json(), status="running"))
        return ok(req)

    c, key = fixture(tmp_path, route)
    c.enable_staggered()
    with c.db.tx() as db:
        db.execute("UPDATE series SET choice=json_set(choice,'$.mode','staggered')")
    c.step(1)
    c.step(5)
    restored = Coordinator(Ledger(tmp_path), c.clients, c.bindings, c.admit)
    restored.enable_staggered()
    restored.db.recover()
    restored.step(50)
    row = restored.db.view(key)
    a, b = row["latest"]
    assert a["live"]["ready"] == 1 and b["state"] == "unknown"
    assert restored.reconcile(row, b, "b") == ["b"]
    restored.step(100)
    assert restored.db.view(key)["latest"][1]["state"] == "done"
    assert sent == ["a", "b"]


def test_stagger_protects_unknown_submissions_and_short_or_single_plans(tmp_path):
    c, key = fixture(tmp_path, ok)
    c.enable_staggered()
    plan = c.db.view(key)["plan"]
    assert c.schedules(plan)[0] == "sequential"
    assert c.schedules(dict(plan, focus={"side": "a"})) == ["sequential"]
    for state in ("unknown", "isolated", "sending", "resource", "waiting"):
        assert not eligible("staggered", dict(state=state, live={"ready": 1}), 1000, None)
    for state in ("done", "rejected", "cancelled", "blocked"):
        assert eligible("staggered", dict(state=state), 5, None)


def test_unknown_b_blocks_recovered_a_until_receipt_is_known(tmp_path):
    c, key = fixture(tmp_path, ok)
    c.enable_staggered()
    with c.db.tx() as db:
        db.execute("UPDATE series SET choice=json_set(choice,'$.mode','staggered')")
    a, b = c.db.view(key)["latest"]
    c.db.update(a["id"], "blocked")
    c.db.update(b["id"], "unknown")
    c.step(1)
    assert not [e for e in c.db.events(key) if e["type"] == "sending"]
    c.db.update(b["id"], "done", batch="b")
    c.step(21)
    assert c.db.view(key)["latest"][0]["state"] == "active"


def test_same_timestamp_uses_submission_order_for_resource_admission(tmp_path):
    c, first = fixture(tmp_path, ok)
    _, second = fixture(tmp_path, ok)
    with c.db.tx() as db:
        db.execute("UPDATE series SET created=123")
    assert c.db.keys(active=True) == [first, second]
    c.step(1)
    assert c.db.view(first)["latest"][0]["state"] == "active"
    assert c.db.view(second)["latest"][0]["state"] == "delayed"
