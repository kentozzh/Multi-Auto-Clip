"""Repair only the launchers used by maac, under the existing startup lock."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from uuid import uuid4


def replace(path, data):
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _inspect(host, env, base, binary):
    cfg = env / "pyvenv.cfg"
    exe = env / "Scripts" / binary
    target = host / "runtime" / base
    for path in (cfg, exe, target / "python.exe"):
        if not path.is_file() or path.resolve() != path:
            raise RuntimeError(f"缺少本地运行文件或路径被重定向：{path}")
    original = cfg.read_bytes()
    text = original.decode("utf-8-sig")
    homes = re.findall(r"(?mi)^home\s*=\s*([^\r\n]+)", text)
    if len(homes) != 1:
        raise RuntimeError(f"无法识别虚拟环境：{cfg}")
    old = Path(homes[0].strip())
    if old == target:
        return None
    if not old.is_absolute() or old.parts[-4:] != ("runtime", "host13", "runtime", base):
        raise RuntimeError(f"虚拟环境来源与本项目不符：{cfg}")
    root = old.parents[3]
    def update(m):
        key, value = m.groups()
        if key == "home":
            value = str(target)
        elif key == "executable":
            value = str(target / "python.exe")
        else:
            value = value.replace(str(root / "runtime"), str(host.parent))
        return f"{key} = {value}"
    new = re.sub(r"(?m)^(home|command|executable)\s*=\s*([^\r\n]+)", update, text)
    return root, cfg, original, new.encode("utf8"), exe, target


def prepare(host, *, busy, require_sdk=False):
    host = host.resolve()
    runtime = host / "runtime"
    project = host.parents[1]
    sdk = host.parent / "mcp-venv"
    envs = [(runtime / "python-a", "python311", "python3.exe"),
            (runtime / "python-b", "python312", "python.exe"),
            (host / ".cache/hive-ocr", "python311", "python.exe")]
    if require_sdk or (sdk / "pyvenv.cfg").is_file():
        envs.append((sdk, "python311", "python.exe"))
    edits = []
    for env, base, binary in envs:
        try:
            change = _inspect(host, env, base, binary)
        except (OSError, ValueError, RuntimeError):
            if env != sdk or require_sdk:
                raise
            print("可选 MCP 环境异常，请重新安装 SDK。", file=sys.stderr)
            continue
        if change:
            edits.append(change)

    roots = {row[0] for row in edits if row[1].parent != sdk}
    if len(roots) > 1:
        raise RuntimeError("各引擎来自不同部署，请核对环境目录。")
    # Record the previous root before touching any cfg. A crash between renames
    # can then be retried, even if the last interpreter has already been fixed.
    for name in ("desk-v1", "desk-v1-cpu"):
        home = runtime / name
        marker = home / "portable.json"
        if not home.is_dir():
            continue
        if home.resolve() != home or marker.resolve() != marker:
            raise RuntimeError("工作台目录不能重定向")
        if marker.exists():
            state = json.loads(marker.read_text("utf8"))
            if Path(state["roots"][-1]) == project:
                continue
        else:
            if not roots and busy:
                continue
            prior = list(map(str, roots))
            binding = home / "bindings.json"
            state = dict(roots=prior, anchor=prior[0] if prior else str(project),
                         bindings=json.loads(binding.read_text("utf8")) if binding.exists() else None,
                         history=[])
        if busy:
            raise RuntimeError("请先关闭原工作台再移动部署。")
        state["roots"].append(str(project))
        replace(marker, json.dumps(state, ensure_ascii=False, indent=2).encode("utf8"))

    if edits and busy:
        raise RuntimeError("请在工作台退出后再修复虚拟环境。")
    changed = []
    try:
        for _, cfg, original, data, exe, target in edits:
            replace(cfg, data)
            changed.append((cfg, original))
            probe = subprocess.run(
                [exe, "-IBS", "-X", "utf8", "-c", "import sys; print(sys.base_prefix)"],
                cwd=host, capture_output=True, timeout=15)
            if probe.returncode or Path(probe.stdout.decode("utf8").strip()) != target:
                raise RuntimeError(f"虚拟环境自检失败：{cfg}")
    except BaseException:
        for cfg, original in reversed(changed):
            replace(cfg, original)
        raise
    if changed:
        print(f"已修复 {len(changed)} 个 Python 虚拟环境的路径。", file=sys.stderr)
