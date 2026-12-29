"""Bind local tools, models and input identity to a reproducible, path-redacted record."""

import os
import platform
import shutil
import subprocess
from pathlib import Path

from .fixtures import ROOT, RUNTIME, digest, sha

FILES = {
    "a_vad": [".cache/models/silero_vad.onnx"],
    "asr": [
        f".cache/models/faster-whisper-base.en/{n}"
        for n in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt")
    ],
    "cuda": [
        f".cache/cuda-whisper/bin/{n}.dll" for n in ("cublas64_12", "cublasLt64_12")
    ]
    + ["runtime/python-a/Lib/site-packages/ctranslate2/cudnn64_9.dll"],
    "ocr": [
        f".cache/hive-ocr/models/{stage}/inference.{suffix}"
        for stage in ("det", "rec")
        for suffix in ("pdmodel", "pdiparams")
    ],
    "dictionary": [
        ".cache/hive-ocr/Lib/site-packages/paddleocr/ppocr/utils/en_dict.txt"
    ],
    "b_vad": [
        "runtime/python-b/Lib/site-packages/silero_vad_lite/data/" + n
        for n in ("silero_vad_lite.dll", "silero_vad.onnx")
    ],
    "config": [
        "engines/a/uv.lock",
        "engines/a/pyproject.toml",
        "engines/b/pyproject.toml",
        "tools/host-packages.json",
        "reference/files.json",
        "runtime/sample/inputs.json",
    ],
}


def assets(root, fonts, missing=None):
    result = {}
    for scope, names in FILES.items():
        for name in names:
            path = root / name
            if (
                not path.is_file()
                or not path.stat().st_size
                or not path.resolve().is_relative_to(root)
            ):
                if missing is None:
                    raise FileNotFoundError(f"{scope}: {name}")
                missing.setdefault(scope, []).append(name)
                continue
            result[name] = sha(path)
    for name in ("consola.ttf", "arial.ttf"):
        path = fonts / name
        if path.is_file():
            result["Fonts/" + name] = sha(path)
            break
    else:
        if missing is None:
            raise FileNotFoundError("timecode: no Consolas or Arial")
        missing["timecode"] = ["consola.ttf or arial.ttf"]
    return result


def tools():
    info = {}
    for name in ("ffmpeg", "ffprobe"):
        path = ROOT / "tools" / (name + ".exe")
        if not path.is_file() or Path(shutil.which(name) or "").resolve() != path:
            raise FileNotFoundError(f"Expected lab copy of {name}")
        version = subprocess.check_output(
            [path, "-version"], text=True, timeout=15
        ).splitlines()[0]
        info[name] = {"build": version.split()[2], "sha256": sha(path)}
    if info["ffmpeg"]["build"] != info["ffprobe"]["build"]:
        raise ValueError("FFmpeg/ffprobe builds differ")
    return info


def inventory():
    missing = {}
    try:
        gpu = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,driver_version",
                "--format=csv,noheader",
            ],
            text=True,
            timeout=15,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        gpu = None
        missing["gpu"] = ["nvidia-smi"]
    return {
        # CPython 3.11 and 3.12 assign different consumer names to Windows build 26100.
        "os": [platform.system(), platform.version(), platform.machine()],
        "cpu": platform.processor(),
        "threads": os.cpu_count(),
        "gpu": gpu,
        "tools": tools(),
        "assets": assets(ROOT, Path(os.environ["WINDIR"]) / "Fonts", missing),
        "missing": missing,
        "code": {
            p.relative_to(ROOT).as_posix(): sha(p)
            for root in ("engines", "phasezero")
            for p in (ROOT / root).rglob("*")
            if p.is_file() and p.suffix != ".pyc"
        },
        "free_bytes": shutil.disk_usage(RUNTIME).free,
    }


def binding(engine):
    """Freeze the current lab identity before starting the measured series."""
    info = inventory()
    info.pop("free_bytes")
    relevant = (
        {"config", "b_vad"}
        if engine == "b"
        else set(FILES) - {"b_vad"} | {"gpu", "timecode"}
    )
    if relevant.intersection(info["missing"]):
        raise ValueError(f"Missing {engine} runtime assets: {info['missing']}")
    return digest(info)
