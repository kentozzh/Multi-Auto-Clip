"""Read-only settings diagnostics. The scheduler still prices each real task."""

import csv
import ctypes
import os
import platform
import shutil
import subprocess
import sys
from threading import Lock

from .native import ROOT, RUN
from .resources import GPU_BUSY, GPU_PARALLEL, GPU_SERIAL, SAFETY, cpu_limits, cpu_snapshot

PROFILES = ("all", "dual", "mix", "prefixed", "highlight")
LOADS = {"cpu": "CPU", "gpu": "GPU", "nvenc": "编码器", "nvdec": "解码器"}
_probe = Lock()


def _cores():
    # RelationProcessorCore returns one variable-length record per physical core.
    query = ctypes.windll.kernel32.GetLogicalProcessorInformationEx
    size = ctypes.c_ulong()
    query(0, None, ctypes.byref(size))
    if not size.value:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if not query(0, buf, ctypes.byref(size)):
        return None
    offset = count = 0
    while offset + 8 <= size.value:
        length = ctypes.c_ulong.from_buffer(buf, offset + 4).value
        if length < 8 or length > size.value - offset:
            return None
        offset += length
        count += 1
    return count or None


def _number(value):
    value = value.strip()
    return int(value) if value.isascii() and value.isdecimal() else None


def display_adapters():
    """Windows display names only. Display adapters do not prove CUDA support."""
    if os.name != "nt":
        return []

    class Display(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("name", ctypes.c_wchar * 32),
                    ("description", ctypes.c_wchar * 128), ("flags", ctypes.c_uint32),
                    ("identifier", ctypes.c_wchar * 128), ("key", ctypes.c_wchar * 128)]

    names = []
    item = Display(size=ctypes.sizeof(Display))
    index = 0
    while ctypes.windll.user32.EnumDisplayDevicesW(None, index, ctypes.byref(item), 0):
        if item.description and item.description not in names and not item.flags & 8:
            names.append(item.description)
        index += 1
    return names


def nvidia():
    fields = "name,driver_version,memory.total,memory.free,utilization.gpu,utilization.encoder,utilization.decoder"
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--id=0", "--query-gpu=" + fields, "--format=csv,noheader,nounits"],
            text=True, timeout=4, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        name, driver, *metrics = next(csv.reader(output.splitlines(), skipinitialspace=True))
        total, free, gpu, enc, dec = map(_number, metrics)
        if not total or not name:
            raise ValueError("GPU memory unavailable")
        return dict(gpu_status="ok", gpu_name=name, driver=driver, vram_total=total,
                    vram=free, gpu=gpu, nvenc=enc, nvdec=dec)
    except FileNotFoundError:
        status = "missing"
    except (OSError, ValueError, subprocess.SubprocessError, csv.Error, StopIteration):
        status = "error"
    return dict(gpu_status=status, display=" / ".join(display_adapters()))


def sample():
    from phasezero.inventory import FILES

    arch = platform.machine()
    row = dict(windows_x64=os.name == "nt" and arch.lower() in ("amd64", "x86_64"),
               os=platform.system(), arch=arch, threads=os.cpu_count(), drive=RUN.drive)
    if os.name != "nt":
        return row
    import winreg
    version = sys.getwindowsversion()
    row["os"] = "Windows " + ("11" if version.build >= 22000 else str(version.major))
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            row["cpu_name"] = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
    except OSError:
        pass
    row["cores"] = _cores()
    status = (ctypes.c_uint64 * 8)()
    status[0] = ctypes.sizeof(status)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        row["ram_total"] = status[1] // 2**20
    try:
        row["disk_total"] = shutil.disk_usage(RUN).total // 2**20
        row.update(cpu_snapshot())
    except OSError:
        pass
    row.update(nvidia())
    row["cuda"] = all((ROOT / path).is_file() for path in FILES["cuda"])
    return row


def assess(row, ram, vram, limit, *, parallel=False):
    """Separate incompatible hardware from recoverable pressure and missing readings."""
    if not row.get("windows_x64"):
        return dict(state="unsupported", detail="当前部署需要 Windows x64")
    if vram:
        if row.get("gpu_status") == "missing":
            return dict(state="unsupported", detail="未找到 nvidia-smi，请检查 NVIDIA 驱动")
        if row.get("gpu_status") != "ok":
            return dict(state="unknown", detail="无法读取 0 号 NVIDIA 显卡，请检查驱动后重试")
        if not row.get("cuda"):
            return dict(state="unsupported", detail="本地 CUDA 或 cuDNN 运行文件缺失")

    needs = [("ram", "内存", ram)]
    if vram:
        needs.append(("vram", "显存", vram))
    for key, name, minimum in needs:
        total = row.get(key + "_total")
        if total is not None and total < minimum:
            return dict(state="unsupported", detail=f"{name}总量不足 {minimum/1024:g} GiB")
    for key, name, minimum in needs:
        if row.get(key) is None:
            return dict(state="unknown", detail=f"未能读取可用{name}")
        if row[key] < minimum:
            return dict(state="wait", detail=f"需空闲{name} {minimum/1024:g} GiB")
    if row.get("disk") is None:
        return dict(state="unknown", detail="未能读取工作盘空间")
    if row["disk"] * 2**20 <= SAFETY:
        return dict(state="wait", detail="工作盘仅剩安全余量或更少，请清理磁盘")
    for key in (LOADS if vram else ("cpu",)):
        value = row.get(key)
        if value is None:
            if parallel or not vram:
                return dict(state="unknown", detail=f"无法读取{LOADS[key]}负载")
        elif value >= limit:
            return dict(state="wait", detail=f"{LOADS[key]}负载需低于 {limit}%")
    detail = f"需空闲内存 {ram/1024:g} GiB"
    if vram:
        detail += f"、显存 {vram/1024:g} GiB"
    return dict(state="ready", detail=detail)


def evaluate(row, profile, *, parallel, relay):
    mix = profile in ("all", "dual", "mix")
    ram, limit = cpu_limits(mix, profile == "prefixed")
    cpu = assess(row, ram, 0, limit)
    if cpu["state"] == "ready":
        cores = 6 if mix else 4
        if (row.get("cores") or cores) < cores or (row.get("threads") or 2*cores) < 2*cores:
            cpu["detail"] += f"。低于建议的 {cores} 核 {2*cores} 线程，制作可能较慢"
        if (row.get("ram_total") or 16384) < 15*1024:
            cpu["detail"] += "。建议配备 16 GB 内存"
    gpu = assess(row, *GPU_SERIAL, GPU_BUSY)
    device = mode = None
    reason = "当前没有可直接推荐的组合，请按检测结果调整后重试。"
    if gpu["state"] == "ready":
        device, mode = "gpu", "sequential"
        reason = "当前只使用一个制作分支，按顺序分发即可。"
        if profile in ("all", "dual"):
            overlap = assess(row, *GPU_PARALLEL, GPU_BUSY, parallel=True)
            if not parallel:
                reason = "当前工作台未启用错峰调度。"
            elif overlap["state"] != "ready":
                reason = f"错峰并行条件未满足，{overlap['detail']}。"
            else:
                gpu = overlap
                mode = "relay" if relay and profile == "all" else "staggered"
                reason = ("三项全选，可在多剧之间接力。" if mode == "relay"
                          else "混剪首片完成后，可同时制作高光。")
                reason += "两集任务建议顺序分发。"
    elif cpu["state"] == "ready":
        device, mode = "cpu", "sequential"
        reason = "CPU 版使用软件编解码，仅支持顺序分发。"
    if gpu["state"] == "ready":
        prefix = "错峰并行" if mode in ("relay", "staggered") else "顺序分发"
        gpu["detail"] = prefix + gpu["detail"]
    return dict(cpu=cpu, gpu=gpu, device=device, mode=mode, reason=reason)


def report(*, parallel, relay):
    with _probe:
        row = sample()
    return dict(machine=row, profiles={
        key: evaluate(row, key, parallel=parallel, relay=relay) for key in PROFILES
    })
