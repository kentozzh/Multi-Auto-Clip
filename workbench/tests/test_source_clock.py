"""Exercise the published A profile with small, local H.264/AAC sources."""

import asyncio
import hashlib
import io
import json
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_clip.media import output_first, prepare
from auto_clip.media.render import render_bundle_clip
from auto_clip.media.technical_review import check_bundle_technical
from auto_clip.media.timeline import MediaError, fraction, rational
from auto_clip.models import BundleClipPolicy, BundleRenderMap, BundleRenderSegment
from auto_clip.phase0 import batch_scope
from workbench.performance import apply_profile
from workbench.source_clock import guard
from .test_web import desk


def test_desk_groups_clock_issues_without_exposing_native_messages(desk):
    api, coordinator = desk
    for i in range(4):
        coordinator.step(100 + 30 * i)
    key = coordinator.db.keys()[0]
    folder = coordinator.db.root / "auto/data"
    folder.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(folder / "jobs.sqlite3") as db:
        db.executescript("""
            CREATE TABLE jobs(job_id TEXT, batch_id TEXT);
            CREATE TABLE checkpoints(job_id TEXT, stage TEXT, item_key TEXT, payload TEXT);
            INSERT INTO jobs VALUES ('x','a'), ('other','different');
        """)
        for job, ep, payload in [
            ("x", 0, dict(excluded="input_invalid", detail="Source clock discontinuity: private")),
            ("x", 1, dict(excluded="media_failed", detail="Audio timestamps overlap; refusing to discard samples")),
            ("other", 2, dict(excluded="input_invalid", duration_ms=800000, max_duration_ms=600000)),
        ]:
            db.execute("INSERT INTO checkpoints VALUES (?, 'perception', ?, ?)",
                       (job, f"ep-{ep}", json.dumps(payload)))
    row = api.get(f"/api/task/{key}?compact=true").json()
    issues = row["attempts"][0]["live"].get("issues", [])
    assert len(issues) == 2
    assert any("第 0 集" in s and "跳变" in s for s in issues)
    assert any("第 1 集" in s and "重叠" in s for s in issues)
    assert "private" not in str(issues)
    # A new title and numbering must still warn on matching content before payment.
    another = api.post("/api/new", json={"title": "新剧", "first": 5,
                       "names": ["5.mp4", "6.mp4"]}).json()["id"]
    with coordinator.db.tx() as db:
        # Match only the second source by its content hash.
        old = json.loads(db.execute("SELECT plan FROM series WHERE id=?", (key,)).fetchone()[0])
        old["episodes"][1]["sha256"] = hashlib.sha256(b"0000ftypabc").hexdigest()
        db.execute("UPDATE series SET plan=? WHERE id=?", (json.dumps(old), key))
    for idx, body in [(5, b"0000ftypabc"), (6, b"0000ftypnew")]:
        assert api.put(f"/api/{another}/episode/{idx}", content=body).is_success
    sealed = api.post(f"/api/{another}/seal").json()
    assert any("第 5 集" in w and "重叠" in w for w in sealed["plan"]["warnings"])
    assert not sealed["attempts"] and not sealed["issues"]


def make_clip(folder, name, vf="null"):
    path = folder / (name + ".mp4")
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=size=160x100:rate=30:duration=3", "-f", "lavfi", "-i",
        "sine=frequency=440:sample_rate=48000:duration=3", "-vf", vf,
        "-fps_mode", "vfr", "-c:v", "libx264", "-threads", "1", "-bf", "0",
        "-c:a", "aac", str(path),
    ], check=True)
    return path


def process(path, dest, *, publish=None, config="one", limit=600):
    return output_first.prepare_media(
        path, dest, BundleClipPolicy(), datetime.now(UTC) + timedelta(seconds=60),
        expected_source_size=path.stat().st_size, expected_source_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
        output_first=True, proxy_max_bytes=7_000_000, on_audio_ready=publish,
        snapshot_sha256=config, max_source_duration_s=limit,
    )


@pytest.fixture
def optimized(monkeypatch):
    monkeypatch.setenv("MAC_PHASE0", "")
    apply_profile("a", True)
    with batch_scope("one"), guard(True):
        yield


def test_confirm_jump_before_speculative_asr_and_recheck_other_batches(tmp_path, monkeypatch, optimized):
    path = make_clip(tmp_path, "broken", "setpts='PTS+if(gte(N,30),12/TB,0)'")
    # Preserve real decoded PTS, simulate the short duration advertised by a damaged MOV.
    reads, published = [], []
    for method in ("_probe_source_packets", "probe"):
        native = getattr(prepare, method)

        def short_header(source, *args, native=native):
            info = native(source, *args)
            if source == path:
                reads.append(source)
                info["format"]["duration"] = "3.0"
            return info

        monkeypatch.setattr(prepare, method, short_header)

    def rejected(config="one"):
        with pytest.raises(MediaError, match="Source clock discontinuity") as error:
            process(path, tmp_path / "work", publish=published.append, config=config)
        assert error.value.code == "input_invalid"

    rejected()
    assert len(reads) == 2 and not published
    rejected()
    assert len(reads) == 2
    rejected("new")
    with batch_scope("other"):
        rejected()
    assert len(reads) == 6 and not published


def test_bad_packet_clock_alone_cannot_exclude_real_source(tmp_path, monkeypatch, optimized):
    path = make_clip(tmp_path, "good")
    original = prepare._probe_source_packets

    def misreported(*args):
        info = original(*args)
        video = info["streams"][0]
        for frame in info["frames"]:
            if frame["stream_index"] == video["index"]:
                frame["pts"] += 300000
        return info

    monkeypatch.setattr(prepare, "_probe_source_packets", misreported)
    assert process(path, tmp_path / "work").source.duration_ms < 3100


def test_cached_duration_still_checks_bytes_deadline_and_policy(tmp_path, optimized):
    path = make_clip(tmp_path, "long")
    with pytest.raises(prepare.SourceDurationError):
        process(path, tmp_path / "work", limit=2)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    size = path.stat().st_size
    assert process(path, tmp_path / "longer", limit=5).proxy
    with path.open("r+b") as file:
        file.write(b"!")
    for delta, code in [(-1, "job_deadline_exceeded"), (30, "source_identity_changed")]:
        with pytest.raises(MediaError) as caught:
            output_first.prepare_media(
                path, tmp_path / "changed", BundleClipPolicy(), datetime.now(UTC) + timedelta(seconds=delta),
                expected_source_hash=digest, expected_source_size=size, snapshot_sha256="one",
                max_source_duration_s=2, output_first=True, proxy_max_bytes=7_000_000,
            )
        assert caught.value.code == code
    path.unlink()
    with pytest.raises(MediaError) as missing:
        output_first.prepare_media(
            path, tmp_path / "missing", BundleClipPolicy(), datetime.now(UTC) + timedelta(seconds=30),
            expected_source_hash=digest, expected_source_size=size, snapshot_sha256="one",
            max_source_duration_s=2, output_first=True, proxy_max_bytes=7_000_000,
        )
    assert missing.value.code == "source_identity_changed"


def test_mixed_bundle_excludes_only_damaged_episode_before_provider_calls(tmp_path, optimized, monkeypatch):
    from auto_clip.config import ConfigSnapshot
    from auto_clip.jobs.cache import CacheStore
    from auto_clip.jobs.output_first import _collect
    from auto_clip.jobs.store import EpisodeUpload, JobStore

    reference = Path("runtime/local-reference/source.json")
    if not reference.exists():
        reference = Path("runtime/host13") / reference
    snapshot = ConfigSnapshot.model_validate(json.loads(reference.read_text(encoding="utf8"))["snapshot"])
    snapshot = snapshot.with_editing_strategy("enhanced")
    files = [make_clip(tmp_path, "normal"), make_clip(tmp_path, "jump", "setpts='PTS+if(gte(N,30),12/TB,0)'"),
             make_clip(tmp_path, "other", "negate")]
    store = JobStore(tmp_path / "db")
    uploads = tuple(EpisodeUpload(f"ep-{i}", i, p.name, io.BytesIO(p.read_bytes()))
                    for i, p in enumerate(files, 1))
    job_id = store.submit_uploads(uploads, snapshot, pipeline="enhanced-1")
    lease = store.claim("test", job_id=job_id)
    job = store.get(job_id)
    broken = job.bundle.episodes[1].asset.path
    for method in ("_probe_source_packets", "probe"):
        native = getattr(prepare, method)

        def damaged_header(path, *args, native=native):
            info = native(path, *args)
            if path == broken:
                info["format"]["duration"] = "3.0"
            return info

        monkeypatch.setattr(prepare, method, damaged_header)

    calls = []
    class Offline:
        def resolve(self, *_):
            return self

        async def generate(self, request, profile, context):
            calls.append(context.logical_call_id)
            return SimpleNamespace(data={"observations": [dict(start_ms=200, end_ms=600, description="scene")]})

        async def transcribe(self, audio, profile, context):
            calls.append(context.logical_call_id)
            return SimpleNamespace(data=None)

    records = asyncio.run(_collect(job, lease, store, CacheStore(store, job), Offline(), None,
                                   BundleClipPolicy(), store.root / "work" / job_id))
    assert [item.episode_index for item, result, _ in records if result and result.observations] == [1, 3]
    assert records[1][2]["excluded"] == "input_invalid"
    assert {call.split(":")[0] for call in calls} == {"ep-1", "ep-3"}
    assert store.get_checkpoint(job_id, "perception", "ep-2")["excluded"] == "input_invalid"


def test_native_and_optimized_video_audio_and_render_are_identical(tmp_path, monkeypatch):
    monkeypatch.setenv("MAC_REPLAY_STABLE_PROXY", "1")
    monkeypatch.setenv("MAC_PHASE0", "")
    sources = [make_clip(tmp_path, "regular"), make_clip(tmp_path, "variable", "select='mod(n,7)'")]

    def produce(enabled):
        apply_profile("a", enabled)
        folder = tmp_path / str(enabled)
        media, parts, checksums = {}, [], []
        with batch_scope(str(enabled)), guard(enabled):
            for i, path in enumerate(sources):
                name = f"ep-{i}"
                source = media[name] = process(path, folder / name)
                checksums.append((source.proxy.sha256, source.audio.sha256, source.timeline))
                scale = source.timeline.streams[0].original_time_base
                origin = fraction(source.timeline.common_origin)
                parts.append(BundleRenderSegment(
                    episode_id=name, episode_index=i, source_hash=source.source.sha256,
                    source_start_ms=500, source_end_ms=2500,
                    source_start_pts=rational((origin + Fraction(1, 2)) / fraction(scale)),
                    source_end_pts=rational((origin + Fraction(5, 2)) / fraction(scale)),
                    source_time_base=scale, output_start_ms=i * 2000, output_end_ms=(i+1) * 2000,
                ))
            plan = SimpleNamespace(render_map=BundleRenderMap(segments=tuple(parts)),
                                   candidate_id="test", bundle_hash="a"*64)
            deadline = datetime.now(UTC) + timedelta(seconds=60)
            policy = BundleClipPolicy()
            clip = render_bundle_clip(media, plan, policy, folder, deadline, output_first=True)
            report = check_bundle_technical(clip, plan, media, policy, deadline, output_first=True)
            assert report.verdict == "pass" and len(report.checks) == 6
            return checksums, clip.media.sha256, report

    original = produce(False)
    assert produce(True) == original


def test_normal_time_offsets_and_continuous_track_do_not_trigger_guard():
    from workbench.source_clock import discontinuity

    video = dict(index=0, codec_type="video", time_base="1/1000")
    audio = dict(index=1, codec_type="audio", time_base="1/48000")
    info = dict(streams=[video, audio], format={"duration": "3"})
    for origin in [-200, 0, 800000]:
        info["frames"] = [dict(stream_index=0, pts=origin + i*40) for i in range(300)]
        info["frames"] += [dict(stream_index=1, pts=(origin+100)*48 + i*1024) for i in range(560)]
        assert discontinuity(info, video) is None
