"""Run the public workbench and launcher tests with the installed runtime."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "runtime/host13"


def dependency_host():
    if HOST.is_dir():
        return HOST
    # A linked checkout may share the installed test interpreters and frozen
    # sample. Never follow an environment override to a different installation.
    exe = Path(sys.executable).resolve()
    host = exe.parents[2]
    if (host.name != "host13" or exe != host / "runtime/python311/python.exe"
            or not all((host / "runtime" / p).is_file() for p in (
                "python-a/Scripts/python3.exe", "python-b/Scripts/python.exe",
                "local-reference/source.json"))):
        raise RuntimeError("Run with the installed host13 runtime/python311/python.exe")
    return host


def main():
    host = dependency_host()
    sdk = ROOT / "runtime/mcp-venv/Scripts/python.exe"
    if not sdk.is_file():
        raise RuntimeError("Install the isolated SDK using tools/mcp-requirements.txt first")
    # Short paths keep nested FFmpeg outputs below Windows path limits.
    with tempfile.TemporaryDirectory(dir=ROOT / "runtime", prefix="qa") as folder:
        lab = Path(folder)
        skip = shutil.ignore_patterns("__pycache__", "*.pyc", ".env*", ".cache", ".venv")
        for name in ("workbench", "engines", "tests", "phasezero", "tools"):
            shutil.copytree(ROOT / name, lab / name, ignore=skip, copy_function=shutil.copyfile)
        data = lab / "runtime"
        (data / "local-reference").mkdir(parents=True)
        shutil.copyfile(host / "runtime/local-reference/source.json", data / "local-reference/source.json")
        env = {k: v for k, v in os.environ.items() if not k.startswith(
            ("DASHSCOPE_", "QWEN_", "MAC_", "CLIPPER_", "AUTO_CLIP_", "PYTEST_")
        )}
        env["MAAC_TEST_SDK_PYTHON"] = str(sdk)
        env["PATH"] = os.pathsep.join([str(host / "tools"), str(host / ".cache/cuda-whisper/bin"), env["PATH"]])
        codes = []
        for side, binary, source, cases in (
            ("a", "python-a/Scripts/python3.exe", "engines/a/src",
             ["tests", "workbench/tests", "--ignore=tests/b"]),
            ("b", "python-b/Scripts/python.exe", "engines/b", ["tests/b"]),
        ):
            sources = [str(lab / source)]
            if side == "a":  # desk publication tests exercise both stores
                sources.append(str(lab / "engines/b"))
            env["PYTHONPATH"] = os.pathsep.join(sources)
            codes.append(subprocess.run(
                [host / "runtime" / binary, "-B", "-X", "utf8", "-m", "pytest", *cases,
                 "-p", "no:cacheprovider", "-q", "-rs", "--durations=10", "--tb=short", "--basetemp", side],
                cwd=lab, env=env,
            ).returncode)
        return max(codes)


if __name__ == "__main__":
    raise SystemExit(main())
