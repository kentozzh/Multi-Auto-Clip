"""Reuse only the native full-stream timing observation, never the verdict."""

import os
import shutil
import subprocess
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock

from .prefix import identity

_scope = ContextVar("presentation_scope", default=None)


@contextmanager
def observations(batch):
    token = _scope.set(batch)
    try:
        yield
    finally:
        _scope.reset(token)


class Presentations:
    def __init__(self):
        self.cache = OrderedDict()
        self.lock = Lock()

    def read(self, decode, path, deadline, tool, batch):
        from auto_clip.media.timeline import _MEDIA_CANCEL, MediaError, remaining, sha256
        from auto_clip.phase0 import record

        binary = shutil.which(tool) if batch else None
        if not binary:
            return decode(path, deadline, tool)
        files = [path, Path(binary)]
        try:
            stamp = identity(files)
            key = batch, stamp[1], stamp[0][3], sha256(path, deadline)
            if identity(files) != stamp:
                return decode(path, deadline, tool)
        except OSError:
            return decode(path, deadline, tool)
        with self.lock:
            cached = self.cache.get(key)
        if cached is not None:
            remaining(deadline)
            cancel = _MEDIA_CANCEL.get()
            if cancel is not None and cancel.is_set():
                raise MediaError("media_failed", "Media processing cancelled")
            record("qc_hit")
            return cached
        result = decode(path, deadline, tool)
        remaining(deadline)
        if all(result) and identity(files) == stamp:
            with self.lock:
                self.cache[key] = result
                if len(self.cache) > 256:
                    self.cache.popitem(last=False)
        return result


def check_grid(text, count):
    """Only the exact CFR clock of the current NVENC output can index the pipe."""
    tick = 0
    valid = False
    for line in text.splitlines():
        if line.startswith("#tb 0:"):
            valid = line.split(":", 1)[1].strip() == "1/15360"
        if line.startswith("0,"):
            _, _, pts, duration, _ = line.split(",", 4)
            if int(pts) != tick or int(duration) != 512:
                return False
            tick += 512
    return valid and count > 0 and tick == count * 512


def stream_samples(args, deadline, indices, consume):
    """Keep the strict framecrc output. Only selected YUV frames cross the bounded pipe."""
    from auto_clip.media import timeline

    cancel = timeline._MEDIA_CANCEL.get()
    def timeout():
        if cancel is not None and cancel.is_set():
            raise timeline.MediaError("media_failed", "Media processing cancelled")
        return min(.25, timeline.remaining(deadline))

    with TemporaryDirectory(dir=Path(args[args.index("-i")+1]).parent) as folder:
        audit = Path(folder)/"clock.txt"
        terms = [f"eq(n\\,{n})" for n in indices]
        select = "+".join("(" + "+".join(terms[i:i+16]) + ")" for i in range(0, len(terms), 16))
        argv = [*args[:-1], str(audit), "-map", "0:v:0", "-vf", "select="+select,
                "-fps_mode", "passthrough", "-c:v", "rawvideo", "-threads:v", "1",
                "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"]
        timeout()
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as stream, ThreadPoolExecutor(1) as pool:
            try:
                proc = timeline.subprocess.Popen(
                    argv, stdout=writer, stderr=subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            finally:
                os.close(writer)

            def read():
                with stream:
                    for n in indices:
                        block = stream.read(1080 * 1920 * 3 // 2)
                        if len(block) != 1080 * 1920 * 3 // 2:
                            raise ValueError("Short raw picture")
                        consume(n, block)
                    if stream.read(1):
                        raise ValueError("Unexpected extra picture")

            try:
                pending = pool.submit(read)
                while True:
                    try:
                        _, errors = proc.communicate(timeout=timeout())
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                proc.kill()
                proc.communicate()
                raise
            if proc.returncode or errors.strip():
                raise ValueError("Strict decode failed")
            pending.result()
            timeout()
            return audit.read_text("utf8")


class Shared:
    """Exchange at most one group. Readers always fall back on missing evidence."""
    def __init__(self, path):
        self.path = path
        self.request = Event()
        self.done = Event()
        self.samples = {}
        self.indices = ()

    def pictures(self, windows, deadline):
        import av
        from auto_clip.media.render import _fit
        from auto_clip.media.timeline import remaining

        canvas = 1080, 1920
        if self.request.is_set() or self.done.is_set() or any(_fit(media, canvas) != canvas for _, media, _ in windows):
            return None
        indices = sorted({int(t*30) for _, _, times in windows for t in times})
        if not 10 <= len(indices) <= 240 or any(t < 0 for _, _, ts in windows for t in ts):
            return None
        try:
            with av.open(str(self.path), timeout=remaining(deadline)) as container:
                stream, = container.streams.video
                codec = stream.codec_context
                self.count = stream.frames
                if ((stream.width, stream.height, codec.name, codec.pix_fmt, codec.color_range,
                     codec.colorspace, stream.start_time, stream.average_rate, stream.time_base)
                        != (1080, 1920, "h264", "yuv420p", 1, 1, 0, 30, Fraction(1, 15360))
                        or indices[-1] >= self.count):
                    return None
        except (av.error.FFmpegError, OSError, AttributeError, ValueError):
            return None
        self.indices = indices
        self.request.set()
        # Preload the corresponding source GOPs while the strict decoder runs.
        # No provisional PTS reaches comparison until every output tick is checked.
        return canvas, {i: [(Fraction(int(t*30), 30), None) for t in ts] for i, _, ts in windows}

    def bind(self, prepared):
        if not self.samples or self.samples.keys() != set(self.indices):
            return None
        return {i: (canvas, {t: self.samples[int(t*30)] for t in points}, targets, source)
                for i, (canvas, points, targets, source) in prepared.items()}

    def inspect(self, args, deadline):
        import av
        import numpy as np
        from auto_clip.enhanced.frame_samples import _thumbnail
        from auto_clip.media.timeline import remaining
        from auto_clip.phase0 import record
        if not self.request.wait(.2) or not self.indices or remaining(deadline) < 95:
            return None
        samples = {}
        def consume(n, pixels):
            frame = av.VideoFrame.from_ndarray(np.frombuffer(pixels, np.uint8).reshape(2880, 1080),
                                               format="yuv420p")
            frame.colorspace = 1
            frame.color_range = 1
            samples[n] = _thumbnail(frame.to_ndarray(format="rgb24"), (1080,1920), (1080,1920))

        raw = stream_samples(args, deadline, self.indices, consume)
        if check_grid(raw, self.count) and len(samples) == len(self.indices):
            self.samples = samples
            record("qc_shared", points=len(samples))
        return raw


@contextmanager
def inspection(enabled):
    if not enabled:
        yield lambda path: nullcontext()
        return
    from auto_clip.enhanced import frame_samples
    from auto_clip.media import technical_review
    from auto_clip.phase0 import record

    current = ContextVar("current_qc", default=None)
    planning = ContextVar("preparing_samples", default=False)
    native = technical_review.run_tool
    decode = technical_review._decode_presentations
    cache = Presentations()
    windows = frame_samples._read_windows
    prepare = frame_samples._prepare

    @contextmanager
    def bridge(path):
        link = Shared(path)
        token = current.set(link)
        try:
            yield link
        finally:
            link.done.set()
            current.reset(token)

    def run(args, deadline):
        link = current.get()
        if (link and args[-2:] == ["framecrc", "-"] and "-xerror" in args
                and Path(args[args.index("-i")+1]) == link.path):
            try:
                raw = link.inspect(args, deadline)
                if raw is not None:
                    return raw
            except (OSError, ValueError, AttributeError, TypeError, IndexError, subprocess.SubprocessError) as exc:
                record("qc_retry", reason=type(exc).__name__)
            finally:
                link.done.set()
        return native(args, deadline)

    def timing(path, deadline, tool):
        batch = _scope.get()
        if not batch or current.get() is not None:
            return decode(path, deadline, tool)
        return cache.read(decode, path, deadline, tool, batch)

    def read(path, items, deadline, stats, **options):
        link = current.get()
        if link and planning.get() and path == link.path and not options.get("source_canvas"):
            try:
                result = link.pictures(items, deadline)
            finally:
                link.request.set()
            if result is not None:
                return result
        return windows(path, items, deadline, stats, **options)

    def prepare_group(items, deadline, batch, stats):
        from auto_clip.media.timeline import remaining
        link = current.get()
        if (not link or link.request.is_set() or remaining(deadline) < 95
                or any(r[0] != link.path for r in items)):
            return prepare(items, deadline, batch, stats)
        token = planning.set(True)
        try:
            prepared = prepare(items, deadline, batch, stats)
        finally:
            planning.reset(token)
        if not link.indices:
            return prepared
        if link.done.wait(min(30, remaining(deadline)/3)):
            verified = link.bind(prepared)
            if verified is not None:
                record("qc_used", events=len(verified))
                return verified
        record("qc_native")
        return prepare(items, deadline, batch, stats)

    frame_samples._prepare = prepare_group
    frame_samples._read_windows = read
    technical_review.run_tool = run
    technical_review._decode_presentations = timing
    try:
        yield bridge
    finally:
        frame_samples._prepare = prepare
        frame_samples._read_windows = windows
        technical_review.run_tool = native
        technical_review._decode_presentations = decode
