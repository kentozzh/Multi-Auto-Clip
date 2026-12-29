"""CPU affinity for subtitle recognition."""

import ctypes
import struct


def topology():
    k = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(16384)
    used = ctypes.c_ulong()
    if not k.GetSystemCpuSetInformation(buf, len(buf), ctypes.byref(used), None, 0):
        raise OSError("Cannot query CPU sets")
    i = 0
    result = []
    while i < used.value:
        size, kind, _, group, n, core, _, _, speed = struct.unpack_from(
            "IIIH5B", buf, i
        )
        if size < 19 or group or kind:
            raise ValueError("Unknown CPU topology")
        result.append((n, core, speed))
        i += size
    return result


def cpu_masks(rows):
    best = max(speed for _, _, speed in rows)
    groups = [{}, {}]
    for n, core, speed in rows:
        groups[int(speed != best)].setdefault(core, n)
    fast, slow = [list(d.values()) for d in groups]
    if len(fast) < 4 or len(slow) < 2:
        raise ValueError("Expected four distinct P cores and two E cores")
    return {
        key: sum(1 << n for n in ids)
        for key, ids in [("p0", fast[:2]), ("p1", fast[2:4]), ("e", slow[:2])]
    }


def performance_masks(count):
    masks = cpu_masks(topology())
    return tuple(masks[f"p{i}"] for i in range(count))
