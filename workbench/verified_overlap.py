"""One optional read-only event check on the completed enhanced file.

The engine still owns the technical verdict, duration floor, hash exclusion,
event decision and publication. A speculative result is local to one delivery.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from datetime import UTC, datetime, timedelta
from threading import Lock
from types import SimpleNamespace

from .prefix import identity, relay_batch
from .qc import inspection, observations


def headroom():
    from .resources import snapshot

    limits = snapshot()
    return (limits["cpu"] < 80 and limits["ram"] >= 12288
            and limits["gpu"] < 85 and limits["nvdec"] < 85)


@contextmanager
def parallel_checks(enabled, *, home=None, capacity=headroom, shared=False):
    if not enabled:
        yield
        return
    from auto_clip.jobs import enhanced, enhanced_delivery as delivery
    from auto_clip.phase0 import record

    slot = Lock()
    current = ContextVar("enhanced_verification", default=None)
    original = enhanced.deliver
    check = delivery.check_bundle_technical
    events = delivery.verify_events

    async def deliver(log, originals, decision, summary, sources, media, policy, work, **options):
        spec = None
        if (log.lease.epoch == 1 and (decision or options.get("run_review"))
                and (home is None or relay_batch(home, "a", log.job.batch_id))):
            spec = SimpleNamespace(decision=decision, sources=sources, media=media, result=None)
            if decision is None:
                review = options["run_review"]

                async def resolve():
                    selected, details = await review()
                    spec.decision = selected
                    return selected, details

                options["run_review"] = resolve
        token = current.set(spec)
        try:
            with observations(log.job.batch_id if shared and spec else None):
                return await original(log, originals, decision, summary, sources, media, policy, work, **options)
        finally:
            current.reset(token)

    def technical(clip, plan, media, policy, deadline, **options):
        spec = current.get()
        args = clip, plan, media, policy, deadline
        if (not spec or clip.render_attempt != 2 or not spec.decision or not spec.decision.changed_segments
                or plan is not spec.decision.selected.plan
                or media is not spec.media or not options.get("output_first")
                or datetime.now(UTC) + timedelta(seconds=120) >= deadline
                or not slot.acquire(blocking=False)):
            return check(*args, **options)
        try:
            try:
                if not capacity():
                    raise RuntimeError("Busy")
                path = clip.media.path
                files = (path, *(v.source.path for v in media.values()))
                before = identity(files)
                pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="verify")
            except Exception:
                record("event_overlap", skipped=True)
                return check(*args, **options)
            with pool, bridge(path if shared and clip.video_encoder == "h264_nvenc" else None) as link:
                start = time.monotonic()
                try:
                    pending = pool.submit(copy_context().run, events, path, spec.decision,
                                          spec.sources, media, deadline)
                except RuntimeError:
                    return check(*args, **options)
                # Even an early technical rejection must drain the reader.
                try:
                    report = check(*args, **options)
                finally:
                    if link is not None:
                        link.done.set()
                checked = time.monotonic()
                try:
                    result = pending.result()
                    if identity(files) == before:
                        spec.result = path, deadline, files, before, result
                except Exception:
                    # The ordinary event check remains authoritative on failure.
                    pass
                record("event_overlap", checked_s=checked-start, total_s=time.monotonic()-start,
                       prepared=spec.result is not None)
                return report
        finally:
            slot.release()

    def verify(path, decision, sources, media, deadline):
        spec = current.get()
        if (spec and spec.result and decision is spec.decision and media is spec.media
                and sources is spec.sources and datetime.now(UTC) < deadline):
            saved_path, cutoff, files, before, data = spec.result
            spec.result = None
            try:
                if saved_path == path and cutoff == deadline and before == identity(files):
                    record("event_overlap_used")
                    return data
            except OSError:
                pass
        return events(path, decision, sources, media, deadline)

    with inspection(shared) as bridge:
        enhanced.deliver = deliver
        delivery.check_bundle_technical = technical
        delivery.verify_events = verify
        try:
            yield
        finally:
            enhanced.deliver = original
            delivery.check_bundle_technical = check
            delivery.verify_events = events
