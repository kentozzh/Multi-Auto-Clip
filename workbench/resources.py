"""Read-only machine samples and admission limits. Apply only before claiming new work."""

import json
import math
import shutil
import subprocess
import time

from .native import RUN

SAFETY = 10 * 2**30
LEGACY_FILE = 360_000_000
GPU_SERIAL = (8192, 3072)
GPU_PARALLEL = (12288, 4608)
GPU_BUSY = 90


def cpu_limits(mix, prefixed):
    """Free MiB and exclusive CPU load ceiling shared with the settings check."""
    if mix:
        return 8192, 80
    return (6144 if prefixed else 4096), 85


def disk_prices(plan):
    """Bytes used by both the sealed draft preview and the admission check."""
    source = plan["bytes"]
    base = dict(base=SAFETY + 2 * source, side=source)
    seconds = [e.get("duration") for e in plan.get("episodes", ())]
    if not seconds or not all(type(s) in (float, int) and math.isfinite(s) and s > 0 for s in seconds):
        return dict(base, enhanced=LEGACY_FILE, highlight=LEGACY_FILE, prefixed=LEGACY_FILE)
    # Output estimates, rounded up by variant. The prefixed version
    # includes an entire episode, so allow 1 MB/s for longer series.
    return dict(base, enhanced=200_000_000, highlight=40_000_000,
                prefixed=max(180, math.ceil(max(seconds))) * 1_000_000)


def counts(choice):
    total, target = choice.get("total"), choice.get("target")
    variants = choice.get("variants")
    if (type(total) is not int or type(target) is not int or min(total, target) < 0
            or not isinstance(variants, list) or not set(variants) <= {"highlight", "prefixed"}):
        return None
    return dict(enhanced=total, highlight=target if "highlight" in variants else 0,
                prefixed=target if "prefixed" in variants else 0)


def output_bytes(prices, choice):
    ordered = counts(choice)
    remaining = choice.get("remaining", ordered)
    if (not ordered or not isinstance(remaining, dict) or ordered.keys() != remaining.keys()
            or any(type(n) is not int or not 0 <= n <= ordered[k] for k, n in remaining.items())
            or sum(remaining.values()) != choice["max_files"]):
        return LEGACY_FILE * choice["max_files"]
    return sum(prices[k] * n for k, n in remaining.items())


def outstanding(row):
    """Reserve all working space but only future exports. Never edit the order."""
    choice = row["choice"]
    if not row.get("plan", {}).get("managed") and (
            choice.get("mode") != "relay" or choice.get("sides") != ["a", "b"]
            or choice.get("variants") != ["highlight", "prefixed"]):
        return choice
    attempts = row["latest"]
    if (len(attempts) != len(choice["sides"])
            or {a["side"] for a in attempts} != set(choice["sides"])):
        return choice
    remaining = counts(choice)
    if (remaining is None or type(choice.get("max_files")) is not int
            or sum(remaining.values()) != choice["max_files"]):
        return choice
    for a in attempts:
        if a["attempt"] != 1:
            return choice
        if a["state"] in ("waiting", "delayed", "resource") and not a.get("batch"):
            continue
        if a["state"] not in ("active", "done") or a.get("why"):
            return choice
        live = a.get("live") or {}
        ready, items = live.get("ready"), live.get("items")
        mix = a["side"] == "a"
        expected = choice["total"] if mix else len(choice["variants"]) * choice["target"]
        if (live.get("errors") or live.get("native") not in ("running", "succeeded", "completed")
                or live.get("expected") != expected or type(ready) is not int
                or not 0 <= ready <= expected or not isinstance(items, list)):
            return choice
        delivered = [item for item in items if item.get("status") == ("succeeded" if mix else "ready")]
        paths = [item.get("path") for item in delivered]
        if len(paths) != ready or not all(paths) or len(set(paths)) != ready:
            return choice
        if mix:
            remaining["enhanced"] -= ready
        elif ready == expected:
            remaining["highlight"] = remaining["prefixed"] = 0
        else:
            for item in delivered:
                variant = item.get("variant")
                if variant not in choice["variants"] or not remaining[variant]:
                    return choice
                remaining[variant] -= 1
    return dict(choice, max_files=sum(remaining.values()), remaining=remaining)


def estimate(plan, choice):
    prices = disk_prices(plan)
    return prices["base"] + prices["side"] * len(choice["sides"]) + output_bytes(prices, choice)


def cpu_snapshot():
    import ctypes
    from phasezero.win_cpu import cpu_times

    status = (ctypes.c_uint64 * 8)()
    status[0] = ctypes.sizeof(status)
    ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    before = cpu_times()
    time.sleep(0.12)
    after = cpu_times()
    cpu = None
    if before and after and after[1] > before[1]:
        cpu = round(100 * (1 - (after[0] - before[0]) / (after[1] - before[1])), 1)
    return dict(cpu=cpu, ram=status[2] // 2**20 if ok else None,
                disk=shutil.disk_usage(RUN).free // 2**20)


def snapshot():
    from phasezero.win_cpu import cpu_times
    from tools.round2_schedule import free

    before = cpu_times()
    ram, vram, disk = free()
    try:
        values = subprocess.check_output(
            [
                "nvidia-smi",
                "--id=0",
                "--query-gpu=utilization.gpu,utilization.encoder,utilization.decoder",
                "--format=csv,noheader,nounits",
            ],
            timeout=3,
            text=True,
            stderr=subprocess.DEVNULL,
        )
        gpu, enc, dec = [int(x) for x in values.split(",")]
    except (ValueError, OSError, subprocess.SubprocessError):
        gpu = enc = dec = None
    time.sleep(0.12)
    after = cpu_times()
    cpu = None
    if before and after and after[1] > before[1]:
        cpu = round(100 * (1 - (after[0] - before[0]) / (after[1] - before[1])), 1)
    return {
        "ram": ram,
        "vram": vram,
        "disk": disk,
        "cpu": cpu,
        "gpu": gpu,
        "nvenc": enc,
        "nvdec": dec,
    }


def read_modes(home, bindings, fingerprint):
    # Only the scoped verification deployment may exercise parallel candidates.
    try:
        raw = json.loads((home / "schedules.json").read_text(encoding="utf8"))
        if (
            raw["bindings"] != bindings
            or not fingerprint
            or raw["fingerprint"] != fingerprint
            or raw["trial"] is not True
            or not isinstance(raw["modes"], list)
            or not set(raw["modes"]) <= {"together", "staggered"}
        ):
            return ()
        return tuple(raw["modes"])
    except (OSError, ValueError, TypeError, KeyError):
        return ()


class Capacity:
    def __init__(self, observe=None, exports=None, *, cpu_only=False):
        self.cpu_only = cpu_only
        self.observe = observe or (cpu_snapshot if cpu_only else snapshot)
        self.exports = exports
        self.last = {}

    def __call__(self, side, plan, choice, *, reservations=(), paused_peer=False):
        try:
            row = self.observe()
            reserved = sum(estimate(p, c) - SAFETY for p, c in reservations)
            self.last = {
                **row,
                "reserved_bytes": reserved,
                "required_bytes": estimate(plan, choice) + reserved,
            }
            if (
                self.exports
                and self.exports.resolve().drive.lower() != RUN.drive.lower()
            ):
                space = shutil.disk_usage(self.exports).free
                self.last["export_free"] = space
                self.last["export_required"] = output_bytes(disk_prices(plan), choice) + sum(
                    output_bytes(disk_prices(p), c) for p, c in reservations)
                if space < self.last["export_required"]:
                    return "归档磁盘空间不足"
        except (OSError, ValueError, RuntimeError):
            self.last = {}
            return "设备额度暂时不可用"
        parallel = choice["mode"] != "sequential" or bool(reservations) or paused_peer
        self.last["parallel"] = parallel
        needed = (
            ("ram", "vram", "disk", "cpu", "gpu", "nvenc", "nvdec")
            if parallel
            else ("ram", "vram", "disk")
        )
        if self.cpu_only:
            if parallel:
                return "CPU 兼容模式仅支持顺序分发"
            needed = ("cpu", "ram", "disk")
        if any(row.get(k) is None for k in needed):
            return "设备额度未知"
        if row["disk"] * 2**20 < self.last["required_bytes"]:
            return "空间不足，预留工作文件、归档及 10 GiB 余量"
        if self.cpu_only:
            mix = "a" in choice["sides"]
            ram, limit = cpu_limits(mix, "prefixed" in choice.get("variants", ()))
            if row["ram"] < ram:
                return f"等待至少 {ram} MiB 可用内存"
            if row["cpu"] >= limit:
                return "CPU 当前繁忙，15 秒后复查"
            return None
        ram, vram = GPU_PARALLEL if parallel else GPU_SERIAL
        if row["ram"] < ram or row["vram"] < vram:
            return f"等待至少 {ram} MiB 内存、{vram} MiB 显存"
        for k in ("cpu", "gpu", "nvenc", "nvdec"):
            if row.get(k) is not None and row[k] >= GPU_BUSY:
                return f"{k.upper()} 当前繁忙，15 秒后复查"
        return None
