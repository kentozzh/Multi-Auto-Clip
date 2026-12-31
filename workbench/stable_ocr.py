"""Two isolated native OCR workers, leased only to one active series at a time."""

import asyncio
import logging
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar

from .mix import scheduling
from .decode import routing


def _blank(line):
    # Paddle sometimes emits whitespace instead of an empty detection list.
    # Leave invalid scores, empty strings and malformed rows for native rejection.
    return (isinstance(line, list) and len(line) == 2
            and isinstance(line[0], str) and line[0].isspace()
            and type(line[1]) in (int, float) and 0 <= line[1] <= 1)


def _cut_reply(reply):
    rows = reply.get("rows")
    if not isinstance(rows, list):
        return reply
    return dict(reply, rows=[
        [row[0], [line for line in row[1] if not _blank(line)]]
        if isinstance(row, list) and len(row) == 2 and isinstance(row[1], list) else row
        for row in rows
    ])


def workers():
    from auto_clip.enhanced.ocr_pool import BatchOCR
    from auto_clip.phase0 import record
    from tools.round3_numeric import performance_masks

    class Pool(BatchOCR):
        damaged = False

        def record(self, **row):
            # The native child retires after an invalid or incomplete reply.
            # Do not let subsequent jobs queue behind a missing lane.
            if row["status"] == "ocr_unavailable":
                self.damaged = True
                logging.getLogger(__name__).warning(
                    "OCR worker unavailable kind=%s combo=%s queue_ms=%.0f total_ms=%.0f",
                    row["kind"], row["combo"], 1000 * row["queue"],
                    1000 * row.get("total", row["queue"]),
                )
            record("ocr_lane", **row)

    return Pool(2, None, profiles=True, masks=performance_masks(2))


class Session:
    """One asyncio worker loop. Keep process startup and shutdown off that loop."""

    def __init__(self, factory):
        self.factory = factory
        self.lock = asyncio.Lock()
        self.count = 0
        self.batch = self.pool = None

    def _open(self):
        self.stack = ExitStack()
        try:
            return self.stack.enter_context(self.factory())
        except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
            self.stack.close()
            return None

    @asynccontextmanager
    async def use(self, batch):
        async with self.lock:
            if not self.count:
                opening = asyncio.create_task(asyncio.to_thread(self._open))
                try:
                    self.pool = await asyncio.shield(opening)
                except asyncio.CancelledError:
                    await opening
                    await asyncio.to_thread(self.stack.close)
                    raise
                self.batch = batch
            own = self.batch == batch and not getattr(self.pool, "damaged", False)
            if own:
                self.count += 1
        try:
            yield self.pool if own else None
        finally:
            if own:
                async with self.lock:
                    self.count -= 1
                    if not self.count:
                        self.batch = self.pool = None
                        await asyncio.to_thread(self.stack.close)


@contextmanager
def accelerated(enabled, *, eligible, factory=workers, render=True, decode=False):
    if not enabled:
        yield
        return
    from auto_clip.jobs import enhanced, enhanced_delivery
    from auto_clip.enhanced import boundaries, ocr_pool
    from auto_clip.phase0 import record

    session = Session(factory)
    overlap = ContextVar("relay_render", default=False)
    execute = enhanced.execute_enhanced
    flags = enhanced.enabled
    delivery_flags = enhanced_delivery.enabled
    native_verify = ocr_pool.verify
    native_recognize = boundaries._recognize

    def recognize(source, ms, deadline_at, *args):
        started = time.monotonic()
        try:
            return native_recognize(source, ms, deadline_at, *args)
        except (OSError, ValueError, RuntimeError) as exc:
            logging.getLogger(__name__).warning(
                "OCR cut failed episode=%s ms=%s error=%s elapsed_ms=%.0f remaining_ms=%.0f",
                source.episode.episode_index, ms, type(exc).__name__,
                1000 * (time.monotonic() - started), 1000 * (deadline_at.timestamp() - time.time()),
            )
            raise

    def verify(reply, request):
        if request["kind"] == "cut":
            reply = _cut_reply(reply)
        return native_verify(reply, request)

    def scoped(option):
        return overlap.get() if option == "A03" else flags(option)

    async def run(lease, store, registry, recorder):
        job = store.get(lease.job_id)
        args = lease, store, registry, recorder
        if lease.epoch != 1 or not job.batch_id or not eligible(job.batch_id):
            return await execute(*args)
        async with session.use(job.batch_id) as pool:
            if pool is None:
                record("ocr_native_fallback")
                return await execute(*args)
            token = overlap.set(render)
            try:
                with pool.bind(store, job, lease), decode_job():
                    return await execute(*args)
            finally:
                overlap.reset(token)

    with scheduling(render), routing(decode) as decode_job:
        ocr_pool.verify = verify
        boundaries._recognize = recognize
        enhanced.enabled = enhanced_delivery.enabled = scoped
        enhanced.execute_enhanced = run
        try:
            yield
        finally:
            ocr_pool.verify = native_verify
            boundaries._recognize = native_recognize
            enhanced.execute_enhanced = execute
            enhanced.enabled = flags
            enhanced_delivery.enabled = delivery_flags
