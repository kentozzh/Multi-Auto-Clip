"""Bound test workers and their media children without changing CPU visibility."""

import ctypes
import os
from ctypes import wintypes

_job = None


class Rate(ctypes.Structure):
    _fields_ = [("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD)]


def limit_tree(percent: int) -> None:
    """Apply a Windows Job Object CPU ceiling for the rest of this worker's life."""
    global _job
    if os.name != "nt" or not 1 <= percent <= 100 or _job is not None:
        raise ValueError("Expected one Windows worker CPU limit between 1 and 100")
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE
    lib.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    lib.CreateJobObjectW.restype = handle
    lib.GetCurrentProcess.restype = handle
    lib.SetInformationJobObject.argtypes = (
        handle,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    lib.AssignProcessToJobObject.argtypes = (handle, handle)
    lib.CloseHandle.argtypes = (handle,)
    job = lib.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    # JobObjectCpuRateControlInformation, ENABLE | HARD_CAP, units of 1/100 percent.
    rate = Rate(0x1 | 0x4, percent * 100)
    if not lib.SetInformationJobObject(
        job, 15, ctypes.byref(rate), ctypes.sizeof(rate)
    ) or not (lib.AssignProcessToJobObject(job, lib.GetCurrentProcess())):
        code = ctypes.get_last_error()
        lib.CloseHandle(job)
        raise ctypes.WinError(code)
    _job = job


def cpu_times():
    """Get cumulative machine-wide idle and total ticks, including non-test load."""
    if os.name != "nt":
        return None
    times = [ctypes.c_ulonglong() for _ in range(3)]
    if ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(t) for t in times)):
        idle, kernel, user = (t.value for t in times)
        return idle, kernel + user
    return None
