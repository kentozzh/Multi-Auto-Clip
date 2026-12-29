"""CPU-only host adapter. Never change the pinned GPU modules on disk."""

import os
from pathlib import Path

from .intake import stamp
from .native import ROOT, configure as native_configure
from workbench.native import config


def configure(side):
    native_configure(side)
    cuda = str(ROOT / ".cache/cuda-whisper/bin")
    os.environ["PATH"] = os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if p != cuda)
    # Older Paddle/OpenBLAS builds require a single OpenMP thread.
    os.environ.update(CUDA_VISIBLE_DEVICES="-1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="2",
                      OPENBLAS_NUM_THREADS="1", CLIPPER_MEDIA_TIMEOUT_SECONDS="7200")
    if side == "b":
        os.environ.update(CLIPPER_WINDOW_WORKERS="1", CLIPPER_REVIEW_PREFETCH="0")
        # Install before web, timeline, batch and runner bind the export function.
        from clipper import media
        export = media.export
        run = media._run

        def software(*args, **kwargs):
            kwargs["prefer_nvenc"] = False
            return export(*args, **kwargs)

        def bounded(program, *args):
            if program == "ffmpeg" and "libx264" in args and "-threads:v" not in args:
                index = args.index("libx264") + 1
                extra = ("-threads:v", str(min(6, os.cpu_count() or 1)))
                if "-preset" not in args:
                    extra += ("-preset", "veryfast", "-crf", "20")
                args = args[:index] + extra + args[index:]
            return run(program, *args)

        media.export = software
        media._run = bounded


def snapshot(raw):
    from auto_clip.config import AppConfig, ConfigSnapshot, freeze_config

    data = ConfigSnapshot.model_validate(raw).config.model_dump(mode="json")
    data["roles"]["asr"] = "asr_default"
    data["profiles"]["asr_default"]["options"].update(device="cpu", compute_type="int8",
                                                        cpu_threads=min(4, os.cpu_count() or 1))
    data["execution"].update(max_active_jobs=1, max_encode_jobs=1, max_prepare_concurrency=1,
                             job_timeout_s=7200)
    data["output"]["video_encoder"] = "libx264"
    return freeze_config(AppConfig.model_validate(data)).with_editing_strategy("enhanced")


def identity(side, home):
    # The native inventory requires cuBLAS, cuDNN and nvidia-smi. Keep the other
    # assets and engine checks, including the exact local FFmpeg build.
    from phasezero.inventory import FILES, sha, tools

    files = {}
    for group, names in FILES.items():
        if group == "cuda":
            continue
        for name in names:
            path = ROOT / name
            if not path.resolve().is_relative_to(ROOT) or not path.stat().st_size:
                raise ValueError(f"CPU 运行文件异常 {name}")
            files[name] = sha(path)
    fonts = Path(os.environ["WINDIR"]) / "Fonts"
    font = next((fonts / n for n in ("consola.ttf", "arial.ttf") if (fonts / n).is_file()), None)
    if not font:
        raise ValueError("缺少 Consolas 或 Arial 字体")
    files[font.name] = sha(font)
    code = {p.relative_to(ROOT).as_posix(): sha(p) for name in ("engines", "phasezero")
            for p in (ROOT / name).rglob("*") if p.is_file() and p.suffix != ".pyc"}
    return stamp(["cpu-v1", side, str(home.resolve()), config(), files, code, tools(),
                  sha(Path(__file__)), min(4, os.cpu_count() or 1)])


def build(side, home):
    if side == "b":
        from .native import build as native_build
        return native_build(side, home)

    from auto_clip.api import create_app
    from auto_clip.jobs.store import JobStore
    from auto_clip.media.render import _ENCODER_ARGS

    cfg = snapshot(config()[0])
    store = JobStore(home / "auto/data")
    _ENCODER_ARGS["libx264"] = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                                 "-threads:v", str(min(6, os.cpu_count() or 1))]
    app = create_app(store, snapshot_loader=lambda: cfg)

    def match(batch, payload):
        with store._db() as db:
            row = db.execute("SELECT bundle_hash,config_hash FROM batches WHERE batch_id=?",
                             (batch,)).fetchone()
            return bool(row and row["bundle_hash"] == payload["bundle"]
                        and row["config_hash"] == cfg.sha256)

    return app, store, match
