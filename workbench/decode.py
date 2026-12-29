"""Batch-scoped decoding for the installed enhanced-1 worker."""

import json
import subprocess
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import lru_cache
from itertools import chain, islice
from pathlib import Path

from .prefix import identity


# Only the measured no-resize, no-padding SDR case. In particular NV12 on
# device is the same 8-bit 4:2:0 image, not a conversion from higher depth.
_PROFILE = dict(codec_name="h264", profile="Constrained Baseline", pix_fmt="yuv420p",
                field_order="progressive", width=1080, height=1920, sample_aspect_ratio="1:1",
                color_range="tv", color_space="bt709", color_transfer="bt709", color_primaries="bt709",
                has_b_frames=0, level=40)
_IDENTITY = (",scale=1080:1920:flags=lanczos,setsar=1,"
             "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black,fps=30,")


def compatible(stream):
    clock = (stream.get("avg_frame_rate"), stream.get("r_frame_rate"), stream.get("time_base"))
    return (clock in (("30/1", "30/1", "1/15360"), ("25/1", "25/1", "1/12800"))
            and stream.get("start_pts") in (0, 512)
            and all(stream.get(k) == v for k, v in _PROFILE.items())
            and not stream.get("side_data_list") and not stream.get("tags", {}).get("rotate"))


def regular(clock):
    base = clock.original_time_base
    if not clock.points:
        return False
    first = clock.points[0].original_pts
    offset = 0 if first.numerator == 0 else 512
    return (base.numerator == 1 and base.denominator in (15360, 12800)
            and all(p.original_pts.numerator == (offset + i * 512) * p.original_pts.denominator
                    for i, p in enumerate(clock.points)))


def direct(args):
    """Change only the device path. Native trim, seeks, FPS, audio and NVENC stay in place."""
    count = args.count("-i")
    if (not 1 <= count <= 8 or args.count("-filter_complex") != 1 or "-hwaccel" in args
            or args.count("-pix_fmt") != 1 or args.count("-c:v") != 1):
        return None
    pix = args.index("-pix_fmt") + 1
    idx = args.index("-filter_complex") + 1
    if args[pix] != "yuv420p" or args[args.index("-c:v")+1] != "h264_nvenc":
        return None
    graph = args[idx]
    if graph.count(_IDENTITY) != count or graph.count("scale=") != count or graph.count("pad=") != count:
        return None
    out = [args[0], "-init_hw_device", "cuda=clip:0", "-xerror"]
    for i, value in enumerate(args[1:], 1):
        if value == "-i":
            out.extend(("-hwaccel", "cuda", "-hwaccel_device", "clip", "-hwaccel_output_format", "cuda"))
        elif i == idx:
            value = graph.replace(_IDENTITY, ",setsar=1,fps=30,")
        elif i == pix:
            value = "cuda"
        out.append(value)
    return out


def available(inputs):
    raw = subprocess.check_output(
        ["nvidia-smi", "--id=0", "--query-gpu=memory.free,utilization.decoder,utilization.encoder",
         "--format=csv,noheader,nounits"], text=True, stderr=subprocess.DEVNULL, timeout=2,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    free, dec, enc = map(int, raw.split(","))
    return free >= 2048 + 256 * inputs and 0 <= dec < 70 and 0 <= enc < 85


@lru_cache(maxsize=128)
def _probe(path, stamp):
    # A render has already verified all source hashes. Cache metadata only,
    # never frames, and require unchanged identity across the metadata read.
    raw = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v", "-show_streams", "-of", "json", str(path)],
        stderr=subprocess.DEVNULL, timeout=3, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    video, = json.loads(raw)["streams"]
    return (compatible(video)
            and int(video["nb_frames"]) * 512 == video["duration_ts"]
            and stamp == identity([path]))


def admit(paths, deadline):
    for name in dict.fromkeys(paths):
        path = Path(name)
        if (path.suffix.lower() != ".mp4" or (deadline-datetime.now(UTC)).total_seconds() < 90
                or not _probe(path, identity([path]))):
            return False
    return available(len(paths))


def dispatch(run, args, deadline, check=admit):
    from auto_clip.media.timeline import MediaToolError, remaining
    from auto_clip.phase0 import record

    candidate = direct(args)
    if candidate and remaining(deadline) > 90:
        paths = [args[i+1] for i, x in enumerate(args) if x == "-i"]
        try:
            allowed = check(paths, deadline)
        except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError):
            allowed = False
        if allowed and remaining(deadline) > 90:
            try:
                result = run(candidate, deadline)
            except MediaToolError:
                # -y overwrites any partial staging file. Cancellation and
                # expired deadlines remain fatal in the native runner.
                record("direct_decode", result="retry")
                remaining(deadline)
            else:
                record("direct_decode", result="ok")
                return result
    return run(args, deadline)


@contextmanager
def routing(enabled):
    """Preserve the native keyframe grouping and immutable source cache keys."""
    if not enabled:
        yield nullcontext
        return
    from auto_clip.enhanced import frame_cache, frame_samples
    from auto_clip.jobs import output_first
    from auto_clip.media import render

    active = ContextVar("accelerated_decode", default=False)
    constant = ContextVar("regular_inputs", default=False)
    bundle = output_first.render_bundle_clip
    native = render.run_tool
    batches = frame_samples.islice
    limit = frame_cache._LIMIT
    users = 0

    @contextmanager
    def job():
        nonlocal users
        with frame_cache._guard:
            users += 1
            # Up to 108 MiB of immutable source pixels for the active series.
            frame_cache._LIMIT = max(8192, limit)
        token = active.set(True)
        try:
            yield
        finally:
            active.reset(token)
            with frame_cache._guard:
                users -= 1
                if not users:
                    frame_cache._LIMIT = limit
                    while len(frame_cache._images) > limit:
                        frame_cache._drop(next(iter(frame_cache._images)))

    def checked(media, plan, *args, **kwargs):
        if not active.get():
            return bundle(media, plan, *args, **kwargs)
        ids = {s.episode_id for s in plan.render_map.segments}
        safe = all(k in media and media[k].timeline.streams
                   and regular(media[k].timeline.streams[0]) for k in ids)
        token = constant.set(safe)
        try:
            return bundle(media, plan, *args, **kwargs)
        finally:
            constant.reset(token)

    def run(args, deadline):
        if not active.get() or not constant.get():
            return native(args, deadline)
        return dispatch(native, args, deadline)

    def group(requests, size):
        if not active.get() or size != 16:
            return batches(requests, size)
        first = next(requests, None)
        if first is None:
            return iter(())
        if (first[-1]-datetime.now(UTC)).total_seconds() > 180:
            size = 48
        return chain((first,), islice(requests, size-1))

    output_first.render_bundle_clip = checked
    render.run_tool = run
    frame_samples.islice = group
    try:
        yield job
    finally:
        output_first.render_bundle_clip = bundle
        render.run_tool = native
        frame_samples.islice = batches
        _probe.cache_clear()
