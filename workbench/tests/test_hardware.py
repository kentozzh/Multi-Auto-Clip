from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from workbench.web import create
from .test_web import desk


def machine(**changes):
    row = dict(windows_x64=True, cores=10, threads=16, ram_total=32000, ram=20000,
               disk=100000, disk_total=500000, cpu=20, gpu=20, nvenc=0, nvdec=0,
               vram=6000, vram_total=8151, gpu_status="ok", cuda=True)
    return row | changes


def advice(profile="all", **values):
    from workbench.hardware import evaluate
    return evaluate(machine(**values), profile, parallel=True, relay=True)


def test_settings_hardware_read_only(desk):
    api, c = desk
    before = c.db.keys()
    result = api.get("/api/hardware")
    assert result.status_code == 200
    assert set(result.json()["profiles"]) == {"all", "dual", "mix", "prefixed", "highlight"}
    assert not c.next_device and c.db.keys() == before
    assert api.get("/api/hardware", headers={"origin":"https://example.com"}).status_code == 403
    assert api.post("/api/hardware").status_code == 405


def test_available_before_credential_setup(monkeypatch):
    from workbench import hardware
    monkeypatch.setattr(hardware, "sample", machine)
    c = SimpleNamespace(db=None, next_device=None, device="cpu")
    app = create(c, None, 8100)
    with TestClient(app, base_url="http://127.0.0.1:8100") as api:
        assert api.get("/api/hardware").json()["profiles"]["all"]["device"] == "gpu"


def test_selections_and_publication_flags():
    from workbench.hardware import evaluate
    assert advice()["mode"] == "relay"
    assert advice("dual")["mode"] == "staggered"
    for profile in ("mix","prefixed","highlight"):
        assert advice(profile)["mode"] == "sequential"
    assert evaluate(machine(), "all", parallel=False, relay=False)["mode"] == "sequential"
    assert evaluate(machine(), "all", parallel=True, relay=False)["mode"] == "staggered"


@pytest.mark.parametrize("field,value", [("vram",4607), ("ram",12287), ("nvdec",None)])
def test_downgrade_to_gpu_sequential(field,value):
    row = advice(**{field:value})
    assert (row["device"],row["mode"]) == ("gpu","sequential")
    assert row["reason"]
    assert advice(vram=4608, ram=12288)["mode"] == "relay"


def test_no_gpu_and_cpu_thresholds():
    for profile, minimum, limit in [("highlight",4096,85), ("prefixed",6144,85), ("all",8192,80)]:
        params = dict(gpu_status="missing", ram=minimum, cpu=limit-1)
        result = advice(profile, **params)
        assert (result["device"],result["mode"]) == ("cpu","sequential")
        assert result["gpu"]["state"] == "unsupported"
        assert advice(profile, **(params | {"ram":minimum-1}))["cpu"]["state"] == "wait"
        assert advice(profile, **(params | {"cpu":limit}))["device"] is None


def test_static_limits_and_temporary_load_are_distinct():
    assert advice(vram_total=2000,vram=2000)["gpu"]["state"] == "unsupported"
    assert advice(cuda=False)["device"] == "cpu"
    assert advice(gpu_status="error")["gpu"]["state"] == "unknown"
    assert advice(vram=3071)["gpu"]["state"] == "wait"
    assert advice(vram=3072)["device"] == "gpu"
    assert advice(nvenc=90)["device"] == "cpu"
    assert advice(cpu=90)["device"] is None
    assert advice(disk=10240)["device"] is None
    assert advice(ram_total=7000,ram=6000)["cpu"]["state"] == "unsupported"
    assert advice(windows_x64=False)["device"] is None
    assert advice(ram=None)["device"] is None


def test_driver_unavailable_and_partial_telemetry(monkeypatch):
    import subprocess
    from workbench import hardware
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw:
                        '"NVIDIA, Test", 600.0, 8192, 4200, 12, N/A, 0')
    gpu = hardware.nvidia()
    assert gpu["gpu_name"] == "NVIDIA, Test" and gpu["nvenc"] is None
    assert gpu["vram"] == 4200
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("nvidia-smi", 3)
    monkeypatch.setattr(subprocess, "check_output", timeout)
    assert hardware.nvidia()["gpu_status"] == "error"


def test_other_graphics_adapter_is_identified_but_not_used_for_cuda(monkeypatch):
    import subprocess
    from workbench import hardware
    def missing(*args, **kwargs):
        raise FileNotFoundError()
    monkeypatch.setattr(subprocess, "check_output", missing)
    monkeypatch.setattr(hardware, "display_adapters", lambda: ["Intel UHD Graphics"])
    gpu = hardware.nvidia()
    assert gpu["display"] == "Intel UHD Graphics"
    assert advice(**gpu)["device"] == "cpu"


def test_slow_cpu_gets_advisory_not_hard_block():
    result = advice(gpu_status="missing", cores=2, threads=4)
    assert result["cpu"]["state"] == "ready"
    assert "核" in result["cpu"]["detail"]
