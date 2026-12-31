from threading import Event
from types import SimpleNamespace

import pytest

from .test_control import fixture, ok


def test_prefixed_guard_checks_batch_and_schedule(tmp_path):
    from workbench.prefix import allowed
    c, key = fixture(tmp_path, ok)
    c.step(1)
    c.step(20)
    job = SimpleNamespace(batch_id="b", variants={"prefixed"}, highlight_count=2)
    assert not allowed(tmp_path, job)
    with c.db.tx() as db:
        db.execute("UPDATE series SET choice=json_set(choice,'$.mode','staggered')")
    assert allowed(tmp_path, job)
    job.variants = {"highlight"}
    assert not allowed(tmp_path, job)
    job.variants = {"prefixed"}
    job.batch_id = "unknown"
    assert not allowed(tmp_path, job)


@pytest.mark.parametrize("variants,start,accepted", [
    (["prefixed"], 42, False),
    (["prefixed"], 100042, False),
    (["highlight", "prefixed"], 114999, False),
    (["prefixed"], 115000, True),
    (["highlight"], 42, True),
])
def test_prefix_checks_final_span_against_its_own_episode(tmp_path, variants, start, accepted):
    from workbench import prefix
    cut = SimpleNamespace(start_ms=start, end_ms=start + 8000)

    class Batch:
        def _screen_pick(self, candidate, evidence, directory, chosen):
            return self.inspect(candidate, SimpleNamespace(spans=[cut]),
                                directory, evidence)
        def inspect(self, *args, **kwargs):
            return "reviewed"

    module = SimpleNamespace(Batch=Batch)
    prefix.install(module, tmp_path)
    batch = module.Batch()
    batch.job = SimpleNamespace(variants=variants)
    batch.timings = {}
    batch.timeline = SimpleNamespace(tracks=[SimpleNamespace(start=0, end=100000),
                                             SimpleNamespace(start=100000, end=200000)])
    result = batch._screen_pick(None, None, tmp_path, [])
    assert result == ("reviewed" if accepted else None)


@pytest.mark.parametrize("side", ["a", "b"])
def test_new_acceleration_only_for_active_first_relay_submission(tmp_path, side):
    from workbench.prefix import relay_batch

    c, key = fixture(tmp_path, ok)
    attempt = next(a for a in c.db.view(key)["latest"] if a["side"] == side)
    c.db.update(attempt["id"], "active", batch="own")
    for mode in ("sequential", "staggered", "relay"):
        with c.db.tx() as db:
            db.execute("UPDATE series SET choice=json_set(choice,'$.mode',?)", (mode,))
        assert relay_batch(tmp_path, side, "own") == (mode == "relay")
    assert not relay_batch(tmp_path, side, "other")
    assert not relay_batch(tmp_path, "b" if side == "a" else "a", "own")
    with c.db.tx() as db:
        db.execute("UPDATE attempts SET attempt=2 WHERE id=?", (attempt["id"],))
    assert not relay_batch(tmp_path, side, "own")
    assert not relay_batch(tmp_path / "missing", side, "own")


def test_prefix_is_private_reused_once_and_only_for_matching_edit(tmp_path):
    from workbench.prefix import PrefixQueue
    source = tmp_path / "original"
    source.write_bytes(b"input")
    ready, finish = Event(), Event()
    output = tmp_path / "1-prefixed.mp4"
    def render(spans, path, variant, **options):
        assert variant == "prefixed"
        path.write_bytes(b"verified")
        ready.set()
        assert finish.wait(3)
    spans = ((0, 90), (100, 120))
    options = {"attenuation_db": 4}
    q = PrefixQueue(tmp_path, [source], render, lambda: True)
    with q:
        q.offer(spans, options)
        assert ready.wait(2)
        q.offer(spans, options)
        finish.set()
    assert q.stats["started"] == 1 and not output.exists()
    assert not q.use(spans, output, {"attenuation_db": 3})
    assert not q.use(tuple(reversed(spans)), output, options)
    assert q.use(spans, output, options)
    assert output.read_bytes() == b"verified"
    assert not q.use(spans, output, options)
    assert q.stats["used"] == 1


@pytest.mark.parametrize("fault", ["pressure", "failed", "changed", "damaged", "unknown"])
def test_prefix_never_publishes_bad_or_stale_work(tmp_path, fault):
    from workbench.prefix import PrefixQueue
    source = tmp_path / "original"
    source.write_bytes(b"input")
    writes = []
    def capacity():
        if fault == "unknown":
            raise OSError()
        return fault != "pressure"
    def render(spans, path, variant, **options):
        writes.append(path)
        if fault == "failed":
            raise ValueError("no file")
        path.write_bytes(b"good")
    with PrefixQueue(tmp_path, [source], render, capacity) as q:
        q.offer(((1, 2),), {})
    if fault == "changed":
        source.write_bytes(b"different input")
    if fault == "damaged":
        writes[0].write_bytes(b"bad")
    output = tmp_path / "1-prefixed.mp4"
    assert not q.use(((1, 2),), output, {})
    assert q.stats["failed"] == int(fault != "pressure")
    assert not output.exists()
    if fault in ("pressure", "unknown"):
        assert not writes

@pytest.mark.parametrize("busy", [dict(ram=12287), dict(vram=4607), dict(disk=12287),
                                  dict(cpu=80), dict(gpu=80), dict(nvenc=50), dict(nvdec=80),
                                  dict(nvenc=None), dict(cpu=None)])
def test_prefix_requires_known_idle_encoder_and_headroom(monkeypatch, busy):
    from workbench import prefix, resources
    row = dict(ram=12288, vram=4608, disk=12288, cpu=79, gpu=79, nvenc=49, nvdec=79)
    monkeypatch.setattr(resources, "snapshot", lambda: row)
    assert prefix.headroom()
    row.update(busy)
    assert not prefix.headroom()


def test_pipeline_requires_full_order_and_preserves_local_limits(tmp_path):
    from workbench.prefix import pipeline_for

    job = SimpleNamespace(highlight_count=3, variants={"prefixed", "highlight"})
    ready = dict(ram=16384, disk=50000, vram=6000)
    assert pipeline_for(job, 2, 10, lambda: ready)
    assert not pipeline_for(job, 2, 2, lambda: ready)
    assert not pipeline_for(job, 3, 10, lambda: ready)
    for field in ready:
        assert not pipeline_for(job, 2, 10, lambda: ready | {field: None})
        assert not pipeline_for(job, 2, 10, lambda: ready | {field: 100})
    job.variants = {"highlight"}
    assert not pipeline_for(job, 2, 10, lambda: ready)


@pytest.mark.parametrize("mode", ["relay", "staggered", "sequential"])
def test_window_dispatch_only_opts_in_to_relay(tmp_path, monkeypatch, mode):
    from workbench import prefix, resources
    c, key = fixture(tmp_path, ok)
    with c.db.tx() as db:
        db.execute("UPDATE series SET choice=json_set(choice,'$.mode',?)", (mode,))
    c.db.update(c.db.view(key)["latest"][1]["id"], "active", batch="own")
    monkeypatch.setattr(resources, "snapshot", lambda: dict(ram=16000, vram=5000, disk=50000))
    model = SimpleNamespace(window_pipeline=True, transfer=object(), window_context=object())

    class Batch:
        job = SimpleNamespace(highlight_count=2, batch_id="own", variants={"highlight", "prefixed"})
        timings = {}

        def read(self, n):
            return n

    def dispatch(adapter, items, read, workers):
        assert adapter.transfer is model.transfer and adapter.window_context is model.window_context
        assert workers == 2 and adapter.window_pipeline == (mode == "relay")
        return list(map(read, items))

    module = SimpleNamespace(Batch=Batch, map_windows=dispatch)
    prefix.install(module, tmp_path, pipeline=True)
    batch = module.Batch()
    assert module.map_windows(model, [4, 3, 2], batch.read, 2) == [4, 3, 2]
    assert model.window_pipeline and batch.timings["window_pipeline"] == (mode == "relay")


@pytest.mark.parametrize("finish", ["ready", "late", "failed", "cancelled"])
def test_prefix_uses_only_remaining_request_time_after_preview(finish):
    from concurrent.futures import Future
    from workbench.prefix import after_preview

    future, done, calls = Future(), Event(), []
    after_preview(future, done, lambda: calls.append("offer"))
    assert not calls
    if finish == "late":
        done.set()
    if finish == "cancelled":
        future.cancel()
    elif finish == "failed":
        future.set_exception(OSError())
    else:
        future.set_result(object())
    assert calls == (["offer"] if finish == "ready" else [])
