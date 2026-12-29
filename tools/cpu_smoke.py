"""Offline host13 smoke test with synthetic sources and fixed editorial decisions."""

import importlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4


def software_only(event, args):
    if event == "socket.connect":
        raise RuntimeError("Unexpected network access")
    if event == "subprocess.Popen":
        command = str(args[1]).lower()
        if any(token in command for token in ("nvidia-smi", "h264_nvenc", "-hwaccel", "scale_cuda")):
            raise RuntimeError("Unexpected hardware acceleration")


def mix(cpu, api, home):
    from auto_clip.media.output_first import prepare_media
    from auto_clip.media.render import render_bundle_clip
    from auto_clip.media.technical_review import check_bundle_technical
    from auto_clip.media.timeline import fraction, rational
    from auto_clip.models import BundleClipPolicy, BundleRenderMap, BundleRenderSegment
    from faster_whisper import WhisperModel

    db = api.ledger.Ledger(home)
    draft = api.intake.draft("CPU本地验证", 1, ["ep1.mp4", "ep2.mp4"])
    key = db.add(draft)
    folder = db.sources / key
    folder.mkdir(exist_ok=True)
    for i in (1, 2):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=180x320:rate=30:duration=62", "-f", "lavfi", "-i",
                        f"sine=frequency={300*i}:sample_rate=48000:duration=62", "-vf",
                        "null" if i == 1 else "hflip", "-c:v", "libx264", "-bf", "0",
                        "-threads:v", "2", "-c:a", "aac", "-f", "mp4", str(folder / f"{i}.media")],
                       check=True)
    plan = api.intake.publish(folder, draft)
    db.seal(key, plan)
    choice = api.contracts.options(plan, True, True, 1, ["highlight", "prefixed"])
    db.confirm(key, plan["fingerprint"], choice, {"a": "offline", "b": "offline"})
    a, b = db.view(key)["latest"]
    assert db.claim(a["id"])
    db.update(a["id"], "active", batch="mixed")
    cfg = cpu.snapshot(cpu.config()[0])
    opts = cfg.config.profiles[cfg.config.roles["asr"]].options
    assert opts.device == "cpu" and cfg.config.output.video_encoder == "libx264"
    model = WhisperModel(str(opts.model_path), device=opts.device, compute_type=opts.compute_type,
                         cpu_threads=opts.cpu_threads, local_files_only=True)
    _, store, _ = cpu.build("a", home)
    api.output.install_a(store, home)
    policy = BundleClipPolicy(video_encoder=cfg.config.output.video_encoder)
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    sources, parts, episodes = {}, [], []
    for i, ep in enumerate(plan["episodes"]):
        name = f"ep{i+1}"
        path = home / f"{name}.mp4"
        os.link(folder / f"{i+1}.media", path)
        source = sources[name] = prepare_media(
            path, home / name, policy, deadline, expected_source_size=ep["size"],
            expected_source_hash=ep["sha256"], output_first=True, proxy_max_bytes=7_000_000,
            snapshot_sha256=cfg.sha256, max_source_duration_s=600)
        if i == 0:
            segments, _ = model.transcribe(str(source.audio.path), language="en", word_timestamps=True)
            print("Whisper", model.model.device, model.model.compute_type, len(list(segments)))
            ocr = subprocess.check_output([
                ".cache/hive-ocr/Scripts/python.exe", "-IB", "-W", "ignore",
                "engines/a/src/auto_clip/enhanced/ocr.py", path, "0", "1000", "2000"
            ], timeout=120)
            samples = json.loads(ocr.splitlines()[-1])
            assert len(samples) == 4
            print("OCR frames", len(samples))
        scale = source.timeline.streams[0].original_time_base
        origin = fraction(source.timeline.common_origin)
        parts.append(BundleRenderSegment(
            episode_id=name, episode_index=i+1, source_hash=ep["sha256"],
            source_start_ms=1000, source_end_ms=61000, source_time_base=scale,
            source_start_pts=rational((origin+Fraction(1))/fraction(scale)),
            source_end_pts=rational((origin+Fraction(61))/fraction(scale)),
            output_start_ms=i*60000, output_end_ms=(i+1)*60000))
        episodes.append(SimpleNamespace(episode_id=name, episode_index=i+1))
    edit = SimpleNamespace(render_map=BundleRenderMap(segments=tuple(parts)),
                           candidate_id="smoke", bundle_hash="f"*64)
    clip = render_bundle_clip(sources, edit, policy, home, deadline, output_first=True)
    report = check_bundle_technical(clip, edit, sources, policy, deadline, output_first=True)
    assert report.verdict == "pass" and len(report.checks) == 6, report
    job = SimpleNamespace(job_id="mix", batch_id="mixed", bundle=SimpleNamespace(episodes=episodes))
    clip.media.path.rename(store._export_path(None, job, list(sources)))
    print("Mix", clip.video_encoder, report.verdict, len(report.checks))
    db.update(a["id"], "done")
    assert db.claim(b["id"])
    db.update(b["id"], "active", batch="highlights")


def highlights(cpu, api, home):
    from clipper import web
    from clipper.batch import Batch
    from clipper.media import Span
    from clipper.store import EpisodeJob
    from clipper.timeline import index_sources

    db = api.ledger.Ledger(home)
    key, = db.keys()
    sources = [db.sources / key / f"{i}.media" for i in (1, 2)]
    api.output.install_b(web, home)
    store = web.Store(home / "highlight/jobs")
    batch = SimpleNamespace(sources=sources, timeline=index_sources(sources))
    job = EpisodeJob("b", "highlights", 1, sources[0], home, frozenset(["highlight","prefixed"]),
                     highlight_count=1, names=("ep1.mp4","ep2.mp4"), folder="offline")
    for variant in ("highlight", "prefixed"):
        temp = home / f"{variant}.mp4"
        Batch.render_spans(batch, (Span(1000, 7000),), temp, variant)
        store.deliver(job, temp, dict(first_episode=1, last_episode=1), 1, variant, False)
    db.update(db.view(key)["latest"][1]["id"], "done")
    files = list(api.output.output_root(home).rglob("*.mp4"))
    assert len(files) == 3
    for file in files:
        info = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams",
                                                  "-show_format", "-of", "json", file]))
        assert [s["codec_name"] for s in info["streams"]] == ["h264","aac"]
        length = float(info["format"]["duration"])
        assert abs(length - {"混剪":120, "高光":6, "高光接原片":68}[file.parent.name]) < .1
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", file,
                        "-map", "0", "-f", "null", "-"], check=True)
        print(file.relative_to(home), length, "s")


def main():
    root = Path(__file__).resolve().parents[1]
    host = root / "runtime/host13"
    if len(sys.argv) == 1:
        sys.path.insert(0, str(root))
        from tools.maac import stage_ui
        package = stage_ui(host)
        name = "desk-smoke" + uuid4().hex[:8] + "-cpu"
        print(host / "runtime" / name, flush=True)
        for side, exe in (("a","python3"),("b","python")):
            subprocess.run([host / f"runtime/python-{side}/Scripts/{exe}.exe", "-EB", "-X", "utf8",
                            Path(__file__).resolve(), side, package, name], cwd=host, check=True,
                           env=dict(os.environ, DASHSCOPE_API_KEY="offline-only"))
        return
    side, package, name = sys.argv[1:]
    if not (name.startswith("desk-smoke") and name.endswith("-cpu") and Path(name).name == name
            and Path.cwd() == host and package.startswith("desk_ui_")):
        raise ValueError("Isolated deployment required")
    sys.addaudithook(software_only)
    sys.path.insert(0, str(host))
    cpu = importlib.import_module(package + ".cpu")
    cpu.configure(side)
    api = SimpleNamespace(**{n:importlib.import_module(package+"."+n)
                             for n in ("ledger", "contracts", "intake", "output")})
    (mix if side == "a" else highlights)(cpu, api, host / "runtime" / name)


if __name__ == "__main__":
    main()
