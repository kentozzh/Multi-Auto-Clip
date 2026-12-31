"""Start the protected first render only when enhanced advice is requested."""

import asyncio
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, timedelta

_pending = ContextVar("pending_base_render", default=None)


@contextmanager
def track_enhancement():
    """Close a started request when the outer advice timeout cancels the HTTP client."""
    from auto_clip.jobs import runner

    original = runner._MeteredBackend.generate

    async def generate(self, request, profile, context):
        if context.logical_call_id != "enhance:1":
            return await original(self, request, profile, context)
        pending = None

        class Recorder:
            async def record(self, event):
                nonlocal pending
                await context.recorder.record(event)
                if event.phase == "generate":
                    if event.event_type == "started":
                        pending = event
                    elif event.event_type in ("failed", "succeeded"):
                        pending = None

        try:
            return await original(self, request, profile, replace(context, recorder=Recorder()))
        except asyncio.CancelledError:
            now = datetime.now(UTC)
            if pending and now >= context.deadline_at:
                elapsed = max(0, int((now - pending.at).total_seconds() * 1000))
                await context.recorder.record(pending.model_copy(update={
                    "event_type": "failed", "at": now, "error_code": "job_deadline_exceeded",
                    "elapsed_ms": elapsed,
                }))
            raise

    runner._MeteredBackend.generate = generate
    try:
        yield
    finally:
        runner._MeteredBackend.generate = original


def on_request(context, budget=None):
    trigger = _pending.get()
    if trigger is not None and context.logical_call_id == "enhance:1":
        trigger(budget)


def _available(budget):
    from auto_clip.jobs.output_first import _analysis_deadline

    store, lease = budget.store, budget.lease
    job = store.get(lease.job_id)
    return (datetime.now(UTC) + timedelta(seconds=60) < _analysis_deadline(job, lease)
            and store.encode_available(job.snapshot.config.execution.max_encode_jobs))


async def join(review, render, available=_available):
    """Native delivery owns reservations, ordered commits, recovery and publication."""
    from auto_clip.phase0 import record

    task = None
    start = end = None

    async def first():
        nonlocal start, end
        start = time.monotonic()
        try:
            return await render()
        finally:
            end = time.monotonic()

    def trigger(budget):
        nonlocal task
        if task is None and available(budget):
            task = asyncio.create_task(first())

    token = _pending.set(trigger)
    try:
        reviewed = await review()
        selected = time.monotonic()
    except BaseException:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        raise
    finally:
        _pending.reset(token)
    if task is None:
        record("base_overlap", skipped=True)
        return reviewed, await render()
    clip = await task
    record("base_overlap", overlap_ms=max(0, min(selected, end) - start) * 1000,
           elapsed_ms=(max(selected, end) - start) * 1000)
    return reviewed, clip


@contextmanager
def scheduling(enabled):
    """Dedicated A worker only. A03 still checks lease, route, cache and budgets."""
    if not enabled:
        yield
        return
    from auto_clip.jobs import enhanced_delivery, runner

    original = runner._MeteredBackend.generate
    previous = enhanced_delivery._join_review

    async def generate(self, request, profile, context):
        on_request(context, self.budget)
        return await original(self, request, profile, context)

    runner._MeteredBackend.generate = generate
    enhanced_delivery._join_review = join
    try:
        yield
    finally:
        enhanced_delivery._join_review = previous
        runner._MeteredBackend.generate = original
