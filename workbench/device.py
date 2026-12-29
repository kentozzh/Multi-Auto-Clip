"""Keep the existing GPU desk, bindings and task history independent of CPU jobs."""

import os
import shutil
import subprocess
from uuid import uuid4


class Device:
    def __init__(self, runtime, name):
        self.base = runtime / ("desk-" + name)
        self.preference = self.base / "device.txt"

    def home(self, mode):
        return self.base if mode == "gpu" else self.base.with_name(self.base.name + "-cpu")

    def select(self, requested):
        if requested is None and self.preference.exists():
            requested = self.preference.read_text(encoding="ascii").strip()
        if requested in ("cpu", "gpu"):
            return requested
        if requested not in (None, "auto"):
            raise ValueError("设备设置无效，请指定 --device cpu 或 gpu")
        if not shutil.which("nvidia-smi"):
            return "cpu"
        try:
            memory = subprocess.check_output(
                ["nvidia-smi", "--id=0", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                stderr=subprocess.DEVNULL, timeout=5)
            return "gpu" if int(memory.strip()) > 0 else "cpu"
        except (ValueError, OSError, subprocess.SubprocessError):
            return "cpu"

    def save(self, mode):
        self.base.mkdir(parents=True, exist_ok=True)
        temp = self.base / ("device-" + uuid4().hex + ".tmp")
        temp.write_text(mode, encoding="ascii")
        os.replace(temp, self.preference)
