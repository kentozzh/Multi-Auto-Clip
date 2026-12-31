"""Windows launcher for the installed v1 workbench. Uses only the bundled stdlib."""

import argparse
import hashlib
import http.client
import json
import os
import re
import runpy
import socket
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

HOST = Path(__file__).resolve().parents[1] / "runtime/host13"
SDK_PYTHON = HOST.parent / "mcp-venv/Scripts/python.exe"
SDK_SCRIPT = Path(__file__).resolve().with_name("mcp_stdio.py")
LOCAL = "127.0.0.1"

# The engine identity includes host13's native.py. Publish only the coordinator
# and worker entry point separately. The native APIs, identity and cwd stay pinned.
DESK_FILES = (
    "portable.py",
    "mcp_contract.py", "batch_store.py", "manifest.py", "sheet_source.py", "batch_plan.py",
    "batch_commands.py", "batch_retry.py", "batch_import.py", "batch_history.py", "batch_claims.py",
    "batch_dispatch.py", "batch_recovery.py", "batch_outputs.py", "batch_report.py", "batch_view.py",
    "batch_runner.py", "mcp_gateway.py",
    "hardware.py", "static/hardware.js",
    "cpu.py", "device.py", "credentials.py", "static/settings.html", "static/settings.js", "static/defaults.js",
    "__init__.py", "audit.py", "launch.py", "contracts.py", "control.py", "delivery.py",
    "intake.py", "tail.py", "ledger.py", "library.py", "focus.py", "selection.py", "progress.py", "quota.py",
    "performance.py", "mix.py", "source_clock.py", "prefix.py", "highlight.py", "verified_overlap.py", "stable_ocr.py", "decode.py",
    "output.py", "qc.py", "retention.py", "worker.py", "resources.py", "transfer.py", "web.py", "static/index.html",
    "static/tokens.css", "static/base.css", "static/app.css", "static/app.js", "static/progress.js",
)


class LaunchError(RuntimeError):
    """A fixed launcher diagnostic safe to expose on MCP stderr."""


def stage_ui(host, source=None, *, native_review=False, mix_overlap=False, existing=None):
    if native_review and mix_overlap:
        raise ValueError("原生回退不能同时启用混剪调度试验")
    source = source or Path(__file__).resolve().parents[1] / "workbench"
    files = {name: (source / name).read_bytes() for name in DESK_FILES}
    files["native.py"] = b"from workbench.native import ROOT, RUN, build, configure, identity\n"
    if not native_review:
        files["review.enabled"] = b"A\n"
    if mix_overlap:
        files["mix.enabled"] = b"enhance:1\n"
    h = hashlib.sha256()
    for name, data in files.items():
        h.update(name.encode() + hashlib.sha256(data).digest())
    package = host / ("desk_ui_" + h.hexdigest()[:16])
    if existing is not None and (existing != package.name or not package.is_dir()):
        raise LaunchError("当前工作台版本不兼容，已保留现有实例。")
    if not package.exists():
        staging = host / ("stage_" + uuid4().hex)
        staging.mkdir()
        (staging / "static").mkdir()
        for name, data in files.items():
            if name.endswith(".py"):
                compile(data, name, "exec")
            (staging / name).write_bytes(data)
        staging.rename(package)
    if native_review and (package / "review.enabled").exists():
        raise RuntimeError("复核配置与发布目录不符。")
    if not mix_overlap and (package / "mix.enabled").exists():
        raise RuntimeError("混剪调度与发布目录不符。")
    if package.resolve().parent != host.resolve() or any(
        (package / name).read_bytes() != data for name, data in files.items()
    ):
        raise LaunchError("工作台发布目录内容异常，已停止更新。")
    return package.name


def parse(args: list[str]) -> argparse.Namespace:
    class Parser(argparse.ArgumentParser):
        def error(self, message):
            if args[:1] == ["mcp"]:
                self.exit(2, "maac mcp 仅接受可选参数 --port（1024 至 65533 的整数）。\n")
            super().error(message)

    cli = Parser(prog="maac", allow_abbrev=False)
    commands = cli.add_subparsers(required=True, dest="command")
    commands.add_parser("repair", help="检查并修复本地 Python 路径，不启动工作台")
    commands.add_parser("stop", help="等待空闲工作台退出，便于迁移项目")
    mcp = commands.add_parser("mcp", help="连接本机工作台并运行 stdio MCP 服务", allow_abbrev=False)
    mcp.add_argument("--port", help="工作台端口，默认复用本机实例，无实例时使用 8100")
    web = commands.add_parser(
        "web",
        help="启动剪辑工作台和两个引擎",
        allow_abbrev=False,
        description="启动本机工作台。切换端口会重启空闲实例，保留原有任务。",
    )
    web.add_argument(
        "--port", default="8100", help="网页端口，默认 8100。另需后续两个连续端口。"
    )
    web.add_argument("--refresh", action="store_true", help="空闲时重启以加载新版工作台")
    web.add_argument("--device", choices=("auto", "gpu", "cpu"), help="指定本地设备，默认沿用已保存版本")
    profile = web.add_mutually_exclusive_group()
    profile.add_argument("--native-review", action="store_true", help="空闲时切回原生逐事件复核")
    profile.add_argument("--mix-overlap", action="store_true", help="试验在混剪增强请求期间渲染基础片")
    options = cli.parse_args(args)
    if options.command in ("repair", "stop"):
        return options
    if options.port is None:
        return options
    if (
        not re.fullmatch("[0-9]{1,5}", options.port)
        or not 1024 <= int(options.port) <= 65533
    ):
        (web if options.command == "web" else mcp).error("--port 必须为 1024 至 65533 的整数")
    options.port = int(options.port)
    return options


def request(port, path):
    conn = http.client.HTTPConnection(LOCAL, port, timeout=5)
    try:
        conn.request("GET", path)
        reply = conn.getresponse()
        if reply.status != 200:
            raise RuntimeError(f"工作台检查失败，HTTP {reply.status}")
        return json.load(reply)
    finally:
        conn.close()


def check_ports(ports):
    for port in sorted(ports):
        try:
            with socket.socket() as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind((LOCAL, port))
        except OSError as err:
            raise LaunchError(
                f"端口 {port} 被占用或不可用，请换一组连续的三个端口。"
            ) from err


def locked(path):
    import msvcrt

    with path.open("a+b") as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return True
        return False  # closing the handle releases the probe lock


class Workbench:
    def __init__(self, root):
        self.root = root
        self.runtime = root / "runtime"
        self.home = self.runtime / "desk-v1"
        self.python = self.runtime / "python-a/Scripts/python3.exe"
        self.lock = self.home / "desk.lock"
        self.package = "workbench"
        self.running = "workbench"
        self.device = None
        self.running_device = "gpu"
        self.running_port = None
        self.setup_only = False
        self.output = None
        self.status = {}

    def verify(self, port):
        status = request(port, "/api/services")
        self.status = status
        self.running_port = port
        package = status.get("package", "workbench")
        if re.fullmatch(r"desk_ui_[0-9a-f]{16}", package):
            self.running = package
        self.running_device = status.get("device", "gpu")
        self.setup_only = status.get("api_key", {}).get("configured") is False
        if self.setup_only:
            return
        home = self.runtime / "desk-v1-cpu" if self.running_device == "cpu" else self.home
        expected = json.loads((home / "bindings.json").read_text(encoding="utf8"))
        if status.get("bindings") != expected or not all(
            status.get("online", {}).get(s) is True for s in "ab"
        ):
            raise LaunchError("工作台身份不匹配或引擎未就绪，已保留当前实例。")

    def current(self):
        if not locked(self.lock):
            return None
        # Also recognize sessions started by the older PowerShell launcher.
        logs = sorted(
            self.runtime.glob("service-*.out"),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        for log in logs:
            text = log.read_text(encoding="utf-8-sig", errors="replace")
            match = re.search(
                r"^http://127\.0\.0\.1:(\d+)\nControl PID (\d+)$", text, re.MULTILINE
            )
            if match:
                port, pid = map(int, match.groups())
                self.verify(port)
                return port, pid
        raise LaunchError("已有实例占用工作目录，无法确认其端口，未启动第二份。")

    def stop_idle(self, port, pid):
        tasks = request(port, "/api/tasks")
        if any(
            s not in {"done", "cancelled", "rejected"}
            for task in tasks
            for s in task["sides"].values()
        ):
            raise RuntimeError(f"端口 {port} 有未结束或待处理的任务，暂不切换。")
        flag = self.home / f"stop-{pid}.request"
        flag.touch(exist_ok=False)
        try:
            for _ in range(180):
                if not locked(self.lock):
                    return
                time.sleep(0.25)
            raise RuntimeError(f"等待端口 {port} 的实例空闲退出超时，未强制终止。")
        except BaseException:
            # Do not leave a deferred stop behind if new work arrived while draining.
            if flag.exists():
                flag.rename(self.home / f"withdrawn-{uuid4().hex}.request")
            raise

    def start(self, port):
        log = self.runtime / ("service-" + uuid4().hex)
        out, err = log.with_suffix(".out"), log.with_suffix(".err")
        print(f"正在启动工作台和两个引擎，端口 {port}–{port + 2}…", flush=True, file=self.output)
        with out.open("xb") as stdout, err.open("xb") as stderr:
            proc = subprocess.Popen(
                [
                    self.python,
                    "-EB",
                    "-X",
                    "utf8",
                    "-u",
                    "-m",
                    self.package + ".launch",
                    "--port",
                    str(port),
                    "--name",
                    "v1",
                    "--library",
                    *(["--device", self.device] if self.device else []),
                ],
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        deadline = time.monotonic() + 210
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"启动失败，请查看 {err}")
            match = re.search(
                r"^Control PID (\d+)$", out.read_text(encoding="utf8"), re.MULTILINE
            )
            if match:
                try:
                    self.verify(port)
                except (OSError, http.client.HTTPException):
                    pass  # Uvicorn writes the PID just before it starts listening.
                else:
                    if self.output is None:
                        print(match[0], out, sep="\n")
                    return
            time.sleep(0.5)
        raise RuntimeError(f"启动超时，请检查 {err}")

    def run(self, port, *, refresh=False, native_review=False, mix_overlap=False, device=None):
        current = self.current()
        self.device = device
        if (current and current[0] == port and not refresh and not native_review and not mix_overlap
                and device in (None, self.running_device)):
            print("工作台已运行，两个引擎均在线。")
            return
        if (current and not self.setup_only and not os.getenv("DASHSCOPE_API_KEY", "").strip()
                and not (self.home / "dashscope.dpapi").is_file()):
            raise RuntimeError("未配置 DASHSCOPE_API_KEY，请检查用户环境变量。")
        old = set(range(current[0], current[0] + 3)) if current else set()
        check_ports(set(range(port, port + 3)) - old)
        self.package = stage_ui(self.root, native_review=native_review, mix_overlap=mix_overlap)
        previous = self.running
        previous_device = self.running_device
        if current:
            self.stop_idle(*current)
        try:
            self.start(port)
        except (RuntimeError, OSError):
            if current and not locked(self.lock):
                self.package = previous
                self.device = previous_device if (self.root / previous / "device.py").is_file() else None
                print(f"新端口启动失败，正在恢复原端口 {current[0]}。", file=sys.stderr)
                self.start(current[0])
            raise


@contextmanager
def startup_lock(app, *, wait=False):
    import msvcrt

    app.home.mkdir(exist_ok=True)
    with (app.home / "maac.lock").open("a+b") as guard:
        guard.seek(0)
        deadline = time.monotonic() + 220
        while True:
            try:
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if not wait or time.monotonic() >= deadline:
                    raise LaunchError("另一个 maac 正在启动工作台，请稍后重试。") from exc
                time.sleep(0.2)
        yield


def listener_pid(port: int) -> int:
    """Resolve the exact IPv4 loopback listener, independently of the service log."""
    import ctypes
    import struct

    table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    size = ctypes.c_ulong()
    buffer = None
    for _ in range(4):
        # TCP_TABLE_OWNER_PID_LISTENER returns a count followed by MIB_TCPROW_OWNER_PID rows.
        error = table(buffer, ctypes.byref(size), False, socket.AF_INET, 3, 0)
        if error == 122:  # ERROR_INSUFFICIENT_BUFFER
            buffer = ctypes.create_string_buffer(size.value)
            continue
        if error:
            raise ctypes.WinError(error)
        count, = struct.unpack_from("<I", buffer)
        for i in range(count):
            _, address, local_port, _, _, pid = struct.unpack_from("<I4sIIII", buffer, 4 + 24 * i)
            if address == socket.inet_aton(LOCAL) and socket.ntohs(local_port & 65535) == port:
                return pid
        break
    raise LaunchError("无法核实本机工作台监听进程。")


def _unique_record(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def read_mcp_record(path: Path) -> dict:
    """Read one bounded endpoint snapshot. Never include record data in errors."""
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024
                or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError
            data = stream.read(1025)
        record = json.loads(data.decode("utf8"), object_pairs_hook=_unique_record)
        if (len(data) > 1024 or not isinstance(record, dict)
                or set(record) != {"pid", "port", "device", "instance", "version", "token", "expires_at"}
                or not isinstance(record["instance"], str)):
            raise ValueError
        expires = datetime.fromisoformat(record["expires_at"])
        if (type(record["pid"]) is not int or record["pid"] <= 0
                or type(record["port"]) is not int or not 1024 <= record["port"] <= 65533
                or type(record["version"]) is not int or record["version"] != 1
                or record["device"] not in ("cpu", "gpu")
                or str(UUID(record["instance"], version=4)) != record["instance"]
                or not re.fullmatch("[A-Za-z0-9_-]{43}", record["token"])
                or expires.utcoffset() != timedelta(0)
                or not timedelta(0) < expires - datetime.now(timezone.utc) <= timedelta(hours=1)):
            raise ValueError
        return record
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        raise LaunchError("工作台 MCP 端点缺失、无效或已过期。") from None


def mcp_endpoint(app: Workbench, port: int | None) -> Path:
    if port is not None and (type(port) is not int or not 1024 <= port <= 65533):
        raise LaunchError("端口必须为 1024 至 65533 的整数。")
    with startup_lock(app, wait=True):
        current = app.current()
        if current is None:
            if port is None:
                port = 8100
            check_ports(set(range(port, port + 3)))
            app.package = stage_ui(app.root)
            app.device = None
            app.output = sys.stderr
            try:
                app.start(port)
            finally:
                app.output = None
            current = app.current()
            if current is None:
                raise LaunchError("工作台启动后未找到控制进程。")
        actual, pid = current
        if port is not None and actual != port:
            raise LaunchError("指定端口与当前工作台冲突，已保留现有实例。")
        # Only reuse an exact deployment, including either of the web review profiles.
        package = app.root / app.running
        if app.status.get("package") != app.running:
            raise LaunchError("当前工作台版本不兼容，已保留现有实例。")
        app.package = stage_ui(app.root, existing=app.running,
                               native_review=not (package / "review.enabled").exists(),
                               mix_overlap=(package / "mix.enabled").exists())
        path = app.home / "mcp-endpoint.json"
        record = read_mcp_record(path)
        preference = app.home / "device.txt"
        saved = preference.read_text(encoding="ascii").strip() if preference.exists() else "auto"
        if (app.status.get("switching") or app.status.get("device") != record["device"]
                or saved not in ("auto", record["device"])):
            raise LaunchError("工作台设备不匹配或正在切换，已保留当前设备。")
        if record["port"] != actual or record["pid"] != pid or listener_pid(actual) != pid:
            raise LaunchError("工作台端口或控制进程不匹配。")
        return path


def run_mcp(app, port):
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "PATH"}}
    cmd = [SDK_PYTHON, "-I", "-B", "-X", "utf8"]
    try:
        ready = SDK_PYTHON.is_file() and SDK_SCRIPT.is_file() and subprocess.run(
            [*cmd, "-c", "import httpx; from mcp.server.stdio import stdio_server"], env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ready = False
    if not ready:
        print("maac mcp 需要独立的 runtime/mcp-venv 环境，请安装 tools/mcp-requirements.txt。", file=sys.stderr)
        return 1
    try:
        endpoint = mcp_endpoint(app, port)
        return subprocess.run([*cmd, SDK_SCRIPT, endpoint, app.package, app.running_device,
                               str(app.running_port)], env=env).returncode
    except LaunchError as exc:
        print(f"maac mcp: {exc}", file=sys.stderr)
    except (OSError, http.client.HTTPException, RuntimeError, ValueError, KeyError, AttributeError, TypeError):
        print("maac mcp 无法核实或连接工作台，请检查部署和本机服务状态。", file=sys.stderr)
    return 1


def main():
    args = parse(sys.argv[1:])
    app = Workbench(HOST)
    if not app.python.is_file() or not (app.runtime / "local-reference/source.json").is_file():
        raise RuntimeError("未找到 host13 的 v1 工作台，请检查部署目录。")
    port = getattr(args, "port", None)
    with startup_lock(app, wait=args.command == "mcp"):
        if args.command == "stop":
            current = app.current()
            if current:
                app.stop_idle(*current)
            print("工作台已停止。")
            return
        busy = locked(app.lock)
        if not busy or args.command == "repair":
            # -I omits the script directory. Load the sibling bootstrap explicitly.
            prepare = runpy.run_path(str(Path(__file__).with_name("portable_env.py")))["prepare"]
            prepare(HOST, busy=busy, require_sdk=args.command == "mcp")
        if args.command == "repair":
            print("本地 Python 路径检查完成。")
            return
        if args.command != "mcp":
            app.run(port, refresh=args.refresh, native_review=args.native_review, mix_overlap=args.mix_overlap,
                    device=args.device)
            if app.setup_only:
                print("请打开本地配置，设置阿里云百炼 API Key 后启动引擎。")
            print(f"http://{LOCAL}:{port}/")
            return
    return run_mcp(app, port)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (
        OSError,
        RuntimeError,
        http.client.HTTPException,
        ValueError,
        KeyError,
    ) as exc:
        sys.exit(f"maac: {exc}")
