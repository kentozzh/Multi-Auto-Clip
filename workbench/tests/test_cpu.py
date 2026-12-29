import json
from pathlib import Path

import pytest

from tools import maac
from workbench.resources import Capacity
from .test_web import desk


def test_cpu_capacity_ignores_gpu_but_keeps_load_disk_and_memory_checks():
    sample = dict(ram=8192, cpu=23, disk=20480)
    capacity = Capacity(lambda: sample, cpu_only=True)
    plan = dict(bytes=1024)
    choice = dict(sides=["a","b"], mode="sequential", max_files=3)
    assert capacity("a", plan, choice) is None
    assert capacity("b", plan, dict(choice, mode="relay"))
    for k, v in [("cpu", 90), ("cpu", None), ("ram", 8191), ("disk", 10000)]:
        original = sample[k]
        sample[k] = v
        assert capacity("a", plan, choice)
        sample[k] = original
    assert Capacity(lambda: sample)("a", plan, choice)
    high = dict(choice, sides=["b"], variants=["highlight"])
    sample["ram"] = 4096
    assert capacity("b", plan, high) is None
    assert capacity("b", plan, dict(high, variants=["prefixed"]))


def test_cpu_snapshot_does_not_mutate_gpu():
    from workbench.cpu import snapshot
    from auto_clip.config import ConfigSnapshot
    path = Path("runtime/host13/runtime/local-reference/source.json")
    if not path.exists():
        pytest.skip("requires installed host")
    raw = json.loads(path.read_text(encoding="utf-8"))["snapshot"]
    cfg = ConfigSnapshot.model_validate(snapshot(raw).model_dump()).config
    assert cfg.output.video_encoder == "libx264"
    assert cfg.profiles[cfg.roles["asr"]].options.device == "cpu"
    assert cfg.profiles[cfg.roles["asr"]].options.compute_type == "int8"
    assert cfg.execution.max_active_jobs == cfg.execution.max_encode_jobs == 1
    assert cfg.execution.max_prepare_concurrency == 1
    assert raw["config"]["roles"]["asr"] == "asr_gpu"
    assert raw["config"]["output"]["video_encoder"] == "h264_nvenc"


def test_switch_requires_idle_and_rejects_late_writes(desk):
    api, c = desk
    c.switchable = True
    assert api.get("/settings").status_code == 200
    assert api.get("/api/services").json()["device"] == "gpu"
    assert api.post("/api/device",json={"device":"bad"}).status_code == 422
    assert api.post("/api/device",json={"device":"cpu"}).status_code == 422
    for i in range(4):
        c.step(100 + 30*i)
    assert api.post("/api/device",json={"device":"cpu"}).is_success
    assert c.next_device == "cpu"
    assert api.post("/api/new",json={"title":"x","names":["a.mp4"]}).status_code == 409


def test_cpu_cli_and_saved_choice(tmp_path):
    assert maac.parse(["web","--device","cpu"]).device == "cpu"
    from workbench.device import Device
    state = Device(tmp_path, "v1")
    assert state.home("cpu") != state.home("gpu")
    assert state.home("gpu") == tmp_path / "desk-v1"
    state.save("cpu")
    assert state.select(None) == "cpu"
    assert state.select("gpu") == "gpu"
    assert state.select(None) == "cpu"


def test_auto_works_without_driver_and_cpu_choice_never_probes(tmp_path, monkeypatch):
    from workbench import device
    state = device.Device(tmp_path, "v1")
    monkeypatch.setattr(device.shutil, "which", lambda name: None)
    assert state.select(None) == "cpu"
    monkeypatch.setattr(device.shutil, "which", lambda name: pytest.fail("driver probe"))
    assert state.select("cpu") == "cpu"


def test_cpu_asset_and_load_checks_do_not_run_nvidia_tools(monkeypatch):
    import subprocess
    from workbench.resources import cpu_snapshot
    from workbench import cpu
    from phasezero import inventory

    root = Path("runtime/host13").resolve()
    if not (root / "runtime/local-reference/source.json").exists():
        pytest.skip("requires installed host")
    monkeypatch.setattr(cpu, "ROOT", root)
    monkeypatch.setattr(cpu, "config", lambda: ({"test": True}, {}))
    monkeypatch.setattr(inventory, "ROOT", root)
    monkeypatch.setenv("PATH", str(root / "tools"))
    execute = subprocess.check_output

    def checked(command, **kwargs):
        assert Path(command[0]).stem in {"ffmpeg", "ffprobe"}
        return execute(command, **kwargs)

    monkeypatch.setattr(subprocess, "check_output", checked)
    monkeypatch.setitem(inventory.FILES, "cuda", ["missing-cuda.dll"])
    assert cpu.identity("a", root / "runtime/desk-check")
    assert cpu_snapshot()["ram"] > 0


def test_sequential_queue_without_gpu(desk):
    _, c = desk
    c.admit = Capacity(lambda: dict(cpu=5, ram=8500, disk=20000), cpu_only=True)
    key, = c.db.keys()
    assert c.schedules(c.db.view(key)["plan"]) == ["sequential"]
    for i in range(4):
        c.step(100 + 30*i)
        a, b = c.db.view(key)["latest"]
        if b["state"] in ("active", "done"):
            assert a["state"] == "done"
    assert b["state"] == "done"


def test_cpu_highlight_process_uses_one_window_and_no_prefetch():
    import subprocess
    import sys
    subprocess.run([sys.executable, "-B", "-c", """
from workbench.cpu import configure
configure("b")
import os
from clipper.windows import worker_count
from types import SimpleNamespace
assert worker_count(SimpleNamespace(window_context=lambda: None)) == 1
assert os.environ["CLIPPER_REVIEW_PREFETCH"] == "0"
assert os.environ["OMP_NUM_THREADS"] == "1"
"""], check=True)
