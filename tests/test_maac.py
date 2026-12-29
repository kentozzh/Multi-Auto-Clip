import pytest

from tools import maac


@pytest.mark.parametrize("value", ["0", "1023", "65534", "65535", "-1", "foo", "8_100"])
def test_bad_port(value):
    with pytest.raises(SystemExit) as e:
        maac.parse(["web", "--port", value])
    assert e.value.code == 2


def test_cli():
    assert maac.parse(["repair"]).command == "repair"
    assert maac.parse(["stop"]).command == "stop"
    assert maac.parse(["web"]).port == 8100
    assert maac.parse(["web", "--port", "1024"]).port == 1024
    assert maac.parse(["web", "--port", "65533"]).port == 65533


def test_mcp_reuse_and_stage(tmp_path, monkeypatch):
    import importlib
    import json
    import shutil
    from datetime import datetime, timedelta, timezone
    from pathlib import Path
    from uuid import uuid4

    assert maac.parse(["mcp"]).port is None
    assert maac.parse(["mcp", "--port", "65533"]).port == 65533
    assert maac.parse(["web", "--device", "cpu", "--refresh"]).refresh
    app = maac.Workbench(tmp_path)
    app.home.mkdir(parents=True)
    package = maac.stage_ui(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    source = Path(maac.__file__).parents[1] / "workbench"
    modules = [p.stem for p in source.glob("batch_*.py")]
    for name in [*modules, "mcp_contract", "manifest", "sheet_source", "mcp_gateway", "launch"]:
        loaded = importlib.import_module(f"{package}.{name}")
        assert Path(loaded.__file__).parent == tmp_path / package
    assert importlib.import_module(f"{package}.native").identity is importlib.import_module("workbench.native").identity
    changed = tmp_path / "source"
    shutil.copytree(tmp_path / package, changed)
    with (changed / "batch_runner.py").open("ab") as output:
        output.write(b"\n# revision\n")
    assert maac.stage_ui(tmp_path, changed) != package

    status = dict(package=package, device="gpu", bindings={"a": "1", "b": "2"},
                  online={"a": True, "b": True})
    (app.home / "bindings.json").write_text(json.dumps(status["bindings"]))
    endpoint = app.home / "mcp-endpoint.json"
    endpoint.write_text(json.dumps(dict(port=8000, pid=234, instance=str(uuid4()),
                                       device="gpu", version=1, token="t" * 43,
                                       expires_at=(datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat())))
    (app.runtime / "service-existing.out").write_text("http://127.0.0.1:8000\nControl PID 234\n")
    monkeypatch.setattr(maac, "locked", lambda path: True)
    monkeypatch.setattr(maac, "request", lambda *args: status)
    monkeypatch.setattr(maac, "listener_pid", lambda port: 234)
    monkeypatch.setattr(app, "stop_idle", lambda *args: pytest.fail("unexpected stop"))
    monkeypatch.setattr(app, "start", lambda *args: pytest.fail("unexpected start"))
    assert maac.mcp_endpoint(app, None) == endpoint
    with pytest.raises(RuntimeError):
        maac.mcp_endpoint(app, 8100)
    for field, bad in (("package", "desk_ui_0000000000000000"), ("bindings", {"a": "changed"})):
        with monkeypatch.context() as patch:
            patch.setitem(status, field, bad)
            with pytest.raises(RuntimeError):
                maac.mcp_endpoint(app, None)


@pytest.fixture
def desk(monkeypatch, tmp_path):
    app = maac.Workbench(tmp_path)
    events = []
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake")
    monkeypatch.setattr(maac, "locked", lambda path: False)
    monkeypatch.setattr(app, "current", lambda: (8100, 234))
    monkeypatch.setattr(app, "start", lambda port: events.append(("start", port)))
    monkeypatch.setattr(
        app, "stop_idle", lambda port, pid: events.append(("stop", port))
    )
    monkeypatch.setattr(maac, "check_ports", lambda ports: events.append(sorted(ports)))
    return app, events


def test_refresh_pins_original_engine_and_installs_output_adapter(desk):
    app, events = desk
    app.run(8100, refresh=True)
    assert events == [[], ("stop", 8100), ("start", 8100)]
    package = app.root / app.package
    assert app.package.startswith("desk_ui_")
    assert (package / "static/progress.js").is_file()
    assert (package / "native.py").read_text().startswith("from workbench.native import")
    assert maac.stage_ui(app.root) == app.package
    (package / "web.py").write_text("unexpected")
    with pytest.raises(RuntimeError):
        app.run(8100, refresh=True)
    assert events.count(("stop", 8100)) == 1
    assert (package / "output.py").is_file()


def test_reuse_without_creating_a_second_worker(desk, monkeypatch):
    app, events = desk
    monkeypatch.delenv("DASHSCOPE_API_KEY")
    app.run(8100)
    assert not events


def test_move_only_after_preflight(desk):
    app, events = desk
    app.run(8200)
    assert events == [[8200, 8201, 8202], ("stop", 8100), ("start", 8200)]


def test_conflict_before_stop(desk, monkeypatch):
    app, events = desk

    def fail(ports):
        assert 8202 in ports
        raise RuntimeError("busy")

    monkeypatch.setattr(maac, "check_ports", fail)
    with pytest.raises(RuntimeError, match="busy"):
        app.run(8200)
    assert not events


def test_missing_key_does_not_stop(desk, monkeypatch):
    app, events = desk
    monkeypatch.delenv("DASHSCOPE_API_KEY")
    with pytest.raises(RuntimeError, match="DASHSCOPE"):
        app.run(8200)
    assert not events


@pytest.mark.parametrize(
    "state",
    [
        "active",
        "paused",
        "unknown",
        "isolated",
        "blocked",
        "sending",
        "waiting",
        "delayed",
        "resource",
    ],
)
def test_cannot_move_with_pending_tasks(tmp_path, monkeypatch, state):
    app = maac.Workbench(tmp_path)
    app.home.mkdir(parents=True)
    monkeypatch.setattr(maac, "request", lambda *args: [{"sides": {"a": state}}])
    with pytest.raises(RuntimeError):
        app.stop_idle(8100, 234)
    assert not list(app.home.glob("stop-*"))


def test_restore_on_start_failure(desk, monkeypatch):
    app, events = desk

    def fail(port):
        events.append(("start", port))
        if port == 8200:
            raise RuntimeError("failure")

    monkeypatch.setattr(app, "start", fail)
    with pytest.raises(RuntimeError, match="failure"):
        app.run(8200)
    assert events[-2:] == [("start", 8200), ("start", 8100)]


@pytest.mark.parametrize("flag", ["--classic", "--exports"])
def test_cannot_select_an_alternate_export_route(flag):
    with pytest.raises(SystemExit):
        maac.parse(["web", flag])
