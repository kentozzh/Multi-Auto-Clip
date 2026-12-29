"""Start the isolated loopback workbench. No foreground window or browser."""

import argparse
import os
import secrets
import socket
import subprocess
import sys
import time
import traceback
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

import httpx
import uvicorn

from .control import Coordinator
from .credentials import ApiKey
from .intake import Gate
from .ledger import Ledger
from . import batch_runner, native, portable
from .device import Device
from .native import ROOT, RUN
from .performance import MIX, REVIEW, active_flags
from .output import output_root
from .quota import Quota, settings
from .resources import Capacity, read_modes
from .retention import Retention
from .web import create


def local(port):
    return f"http://127.0.0.1:{port}"


@contextmanager
def services(home, port, smoke, *, locked=False, api_key=None):
    import msvcrt

    if not 1024 <= port <= 65533:
        raise Gate("无效端口")
    cpu_only = home.name.endswith("-cpu")
    adapter = native
    if cpu_only:
        from . import cpu as adapter
    adapter.configure("a")
    home.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        if not locked:
            lock = stack.enter_context((home / "desk.lock").open("a+b"))
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        for p in range(port, port + 3):
            with socket.socket() as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind(("127.0.0.1", p))
        db = Ledger(home)
        clients = {}
        processes = {}
        policy = settings(home)
        bindings, anchor, migration = portable.plan(db, adapter)
        bindfile = home / "bindings.json"
        if policy != settings(home) or (
            policy and bindfile.exists() and not (home / "quota.sqlite3").exists()
        ):
            raise Gate("配额记录缺失或配置变化")
        quota = Quota(home, policy, create=True) if policy else None
        log = home / ("session-" + uuid4().hex[:10])
        log.mkdir()
        try:
            for i, side in enumerate("ab", 1):
                secret = secrets.token_urlsafe(32)
                binary = RUN / (
                    "python-a/Scripts/python3.exe"
                    if side == "a"
                    else "python-b/Scripts/python.exe"
                )
                env = dict(
                    os.environ,
                    BENCH_SECRET=secret,
                    BENCH_BINDING=bindings[side],
                    BENCH_HOME=str(home),
                    BENCH_IDENTITY_HOME=str(anchor),
                )
                if smoke:
                    env["DASHSCOPE_API_KEY"] = "unconfigured"
                elif api_key is not None:
                    env["DASHSCOPE_API_KEY"] = api_key.value
                out = stack.enter_context((log / f"{side}.log").open("xb"))
                processes[side] = subprocess.Popen(
                    [
                        binary,
                        "-EB",
                        "-X",
                        "utf8",
                        "-u",
                        "-m",
                        __package__ + ".worker",
                        side,
                        str(port + i),
                    ],
                    env=env,
                    cwd=ROOT,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                clients[side] = stack.enter_context(
                    httpx.Client(
                        base_url=local(port + i),
                        headers={"x-internal": secret},
                        trust_env=False,
                        timeout=20,
                    )
                )
            controller = Coordinator(db, clients, bindings, Capacity(cpu_only=cpu_only))
            controller.device = "cpu" if cpu_only else "gpu"
            controller.quota = quota
            controller.review = {s: list(active_flags(s, REVIEW, mix=MIX and not cpu_only, windows=home.name == "desk-v1" and not quota and not MIX))
                                 for s in "ab"}
            for side, proc in processes.items():
                until = time.monotonic() + 90
                while time.monotonic() < until and proc.poll() is None:
                    try:
                        controller.client(side, bindings[side], True)
                        break
                    except (Gate, httpx.HTTPError):
                        time.sleep(0.5)
                else:
                    raise Gate(f"{side} 专用服务未就绪，日志见 {log.name}")
            portable.commit(home, bindings, migration)
            controller.historical_bindings = migration["history"] if migration else []
            print("Ready", bindings, flush=True)
            yield controller
        finally:
            for side, client in clients.items():
                if processes[side].poll() is None:
                    try:
                        client.post("/internal/stop", timeout=3)
                    except httpx.HTTPError:
                        print(side, "stop pending", flush=True)
            for p in processes.values():
                try:
                    p.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    print("Worker draining", p.pid, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument(
        "--multi",
        action="store_true",
        help="Trial deployments with an isolated quota only",
    )
    parser.add_argument(
        "--library", action="store_true", help="Allow verified local master references"
    )
    parser.add_argument("--port", type=int, default=8100)
    parser.add_argument("--name", default="local")
    parser.add_argument("--device", choices=("gpu", "cpu", "auto"))
    args = parser.parse_args()
    if (
        not args.name.isalnum()
        or ROOT != Path.cwd()
        or not (RUN / "local-reference/source.json").is_file()
    ):
        parser.error("Run inside an isolated prepared host")
    state = Device(RUN, "check" + uuid4().hex[:8] if args.check else args.name)
    if args.multi and not settings(state.base):
        parser.error("Multi-series trials require a configured trial quota")
    import msvcrt
    state.base.mkdir(parents=True, exist_ok=True)
    # Hold the original process lock across worker changes and rollback.
    with (state.base / "desk.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        switchable = not args.check and not args.multi and not settings(state.base) and (
            args.name == "v1" or args.name.startswith("sandbox"))
        if not switchable and not args.check and not os.environ.get("DASHSCOPE_API_KEY"):
            parser.error("DASHSCOPE_API_KEY missing")
        mode = state.select(args.device) if switchable else (args.device or "gpu")
        if mode == "auto":
            mode = state.select(mode)
        if mode == "cpu" and (args.multi or settings(state.base)):
            parser.error("配额试验不支持 CPU 模式")
        previous = None
        env, paths = os.environ.copy(), sys.path[:]
        while True:
            try:
                target = run_desk(args, state, mode, switchable, previous)
            except Exception:
                if not previous:
                    raise
                traceback.print_exc()
                target, previous = previous, None
            else:
                if not target:
                    return
                previous = mode
            for key in os.environ.keys() - env.keys():
                del os.environ[key]
            os.environ.update({k: v for k, v in env.items() if os.environ.get(k) != v})
            sys.path[:] = paths
            mode = target


def run_desk(args, state, mode, switchable, previous):
    home = state.home(mode)
    api_key = ApiKey(state.base) if switchable else None
    if api_key is not None and not api_key.value:
        c = Coordinator(None, {}, {}, None)
        c.device = mode
        return serve_ui(args.port, state.base, c, None, api_key)
    with services(home, args.port, args.check, locked=home == state.base, api_key=api_key) as c:
        if args.check:
            return
        out = output_root(home)
        out.mkdir(parents=True, exist_ok=True)
        c.admit.exports = out
        c.multi = args.multi
        if args.library:
            from .library import Library

            c.library = Library(c.db)
        if mode == "gpu" and args.name == "v1" and REVIEW and not args.multi and not c.quota:
            c.enable_staggered(default=True, relay=not MIX)
        if mode == "gpu" and args.name.startswith("trial") and not args.multi:
            c.modes = lambda p: (
                read_modes(home, c.bindings, p.get("fingerprint"))
                if len(p["episodes"]) == 4
                else ()
            )
        c.switchable = switchable
        if switchable and (previous or args.device):
            state.save(mode)
        c.mcp_roots = batch_runner.configured_roots(state.base)
        batch_runner.restore(c.db)
        stop = Event()
        maintenance = Retention(c.library) if c.library else None
        workers = [
            Thread(target=c.serve, args=(stop,), name="desk-control"),
            Thread(target=batch_runner.serve, args=(c, c.mcp_roots, stop), name="desk-batches"),
        ]
        if maintenance:
            workers.append(Thread(target=maintenance.run, args=(stop,), name="desk-retention"))
        started = []
        try:
            for worker in workers:
                worker.start()
                started.append(worker)
            return serve_ui(args.port, state.base, c, out, api_key)
        finally:
            stop.set()
            if maintenance:
                maintenance.wake.set()
            for worker in started:
                worker.join()


def serve_ui(port, base, c, out, api_key):
    app = create(c, out, port, api_key=api_key, base=base)
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", access_log=False,
    ))
    flag = base / f"stop-{os.getpid()}.request"
    if flag.exists():
        flag.rename(base / f"old-stop-{uuid4().hex}.request")
    print(local(port), flush=True)
    print("Control PID", os.getpid(), flush=True)
    stop = Event()

    def shutdown_when_idle():
        while not stop.wait(1):
            if (c.next_device or flag.is_file()) and app.state.begin_shutdown():
                server.should_exit = True
                return

    watcher = Thread(target=shutdown_when_idle, name="desk-shutdown")
    watcher.start()
    try:
        server.run()
        return c.next_device
    finally:
        stop.set()
        watcher.join()


if __name__ == "__main__":
    main()
