"""Available memory, VRAM and disk space."""

import ctypes
import shutil
import subprocess

from phasezero.fixtures import RUNTIME


def memory():
    try:
        return int(
            subprocess.check_output(
                [
                    "nvidia-smi",
                    "--id=0",
                    "--query-gpu=memory.free",
                    "--format=csv,noheader,nounits",
                ],
                timeout=4,
                text=True,
            ).strip()
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def free():
    # Windows MEMORYSTATUSEX begins with two DWORDs and then seven DWORDLONGs.
    status = (ctypes.c_uint64 * 8)()
    status[0] = ctypes.sizeof(status)
    ram = (
        status[2] // 2**20
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        else None
    )
    return ram, memory(), shutil.disk_usage(RUNTIME).free // 2**20
