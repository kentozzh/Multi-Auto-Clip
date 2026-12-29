"""Private loopback bridge for the local stdio process. No engine credentials cross it."""

import ctypes
import json
import os
import secrets
import time
from contextlib import ExitStack, asynccontextmanager, suppress
from pathlib import Path
from uuid import uuid4

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from . import (batch_commands, batch_outputs, batch_plan, batch_recovery, batch_report,
               batch_view, hardware, manifest, sheet_source)
from .batch_runner import configured_roots
from .batch_store import StoreError
from .control import Coordinator, ERRORS
from .intake import MAX_FILE, MAX_SHEET, MAX_TOTAL
from .mcp_contract import RetryPolicy, business_error, catalog, result, validate_call
from .performance import MIX, REVIEW

CATALOG = "/internal/mcp/catalog"
CALL = "/internal/mcp/call"
VERSION = 1
_LIFETIME = 3600


def system_status(c: Coordinator) -> dict:
    ready = c.db is not None
    configured = getattr(c, "mcp_key_configured", ready)
    blockers = []
    if not configured:
        blockers.append("KEY_NOT_CONFIGURED")
    if not getattr(c, "mcp_roots", ()):
        blockers.append("ROOTS_NOT_CONFIGURED")
    engines = dict(a=False, b=False)
    modes = []
    quota = {}
    if ready and configured:
        for side in engines:
            try:
                c.client(side, c.bindings[side], True)
                engines[side] = True
            except ERRORS:
                blockers.append("ENGINE_" + side.upper() + "_UNAVAILABLE")
        if c.account_blocked:
            blockers.append("ACCOUNT_BLOCKED")
        if c.quota:
            quota = {k: v for k, v in c.quota.cfg.items() if k != "group"}
            if not c.quota.healthy():
                blockers.append("QUOTA_UNAVAILABLE")
        modes = c.schedules({"episodes": [{}] * 3}) if c.device == "gpu" else ["sequential"]
    try:
        resources = hardware.report(parallel=REVIEW, relay=REVIEW and not MIX)
    except ERRORS:
        resources = {}
        blockers.append("HARDWARE_UNKNOWN")
    limits = dict(episodes=200, episode_bytes=MAX_FILE, series_bytes=MAX_TOTAL,
                  sheet_bytes=MAX_SHEET, retries=RetryPolicy().model_dump(), quota=quota)
    return dict(version=__package__, device=c.device, engines=engines,
                keys_configured={"dashscope": configured}, resources=resources,
                modes=modes, limits=limits, blockers=blockers)


def _dispatch(c, name, args):
    now = time.time()
    if name == "get_system_status":
        return system_status(c)
    if name == "scan_directory":
        return manifest.scan(c.db, Path(args["root"]), c.mcp_roots, now)
    if name == "parse_sheet":
        return sheet_source.parse_sheet(c.db, Path(args["path"]), c.mcp_roots, now)
    if name == "get_manifest":
        return manifest.read_manifest(c.db, args, now)
    if name == "validate_manifest":
        return manifest.repair(c.db, args, now)
    if name == "preview_batch":
        return batch_plan.preview(c, args, now)
    if name in ("start_batch", "import_series", "start_series"):
        return batch_commands.accept(c, name, args, now)
    if name in ("list_batches", "get_batch", "list_tasks", "get_task", "list_issues"):
        return batch_view.query(c.db, name, args)
    if name == "recover_issue":
        return batch_recovery.recover_issue(c, args, now)
    if name == "list_outputs":
        return batch_outputs.list_outputs(c.db, args)
    if name == "recommend_outputs":
        return batch_outputs.recommend_outputs(c.db, args)
    if name == "get_report":
        return batch_report.get_report(c.db, args)
    raise ValueError("unknown handler")


async def invoke(c: Coordinator, name: str, args: dict) -> dict:
    args = validate_call(name, args)
    try:
        if name != "get_system_status" and (c.db is None or not getattr(c, "mcp_key_configured", True)):
            raise StoreError("SERVICE_UNAVAILABLE")
        if name == "wait_batch":
            data = await batch_view.wait_batch(c.db, args)
        else:
            data = await anyio.to_thread.run_sync(_dispatch, c, name, args)
        warnings = []
        if data.get("stale"):
            warnings.append("STALE")
        if data.get("costs", {}).get("partial"):
            warnings.append("PARTIAL_COST")
        if data.get("state") == "partial":
            warnings.append("PARTIAL_DELIVERY")
        if name == "preview_batch" and any(item.get("options", {}).get("schedule_reason")
                                           for item in data["items"]):
            warnings.append("SCHEDULE_FALLBACK")
        return result(data, warnings, None, name=name)
    except StoreError as exc:
        try:
            error = business_error(exc.code)
        except ValueError:
            error = business_error("INTERNAL_ERROR")
    except Exception:
        error = business_error("INTERNAL_ERROR")
    return result(None, [], error, name=name)


def _private_fd(path):
    """Create a new file with a protected user-only DACL before writing any bytes."""
    if os.name != "nt":
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)

    import msvcrt
    from ctypes import byref, c_void_p, wintypes as wt

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", wt.DWORD), ("descriptor", c_void_p), ("inherit", wt.BOOL)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.CreateFileW.restype = wt.HANDLE

    def check(ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    with ExitStack() as stack:
        token = wt.HANDLE()
        check(security.OpenProcessToken(wt.HANDLE(-1), 8, byref(token)))  # TOKEN_QUERY
        stack.callback(kernel.CloseHandle, token)
        size = wt.DWORD()
        security.GetTokenInformation(token, 1, None, 0, byref(size))  # TokenUser
        user = ctypes.create_string_buffer(size.value)
        check(security.GetTokenInformation(token, 1, user, size, byref(size)))
        sid = wt.LPWSTR()
        check(security.ConvertSidToStringSidW(c_void_p.from_buffer(user), byref(sid)))
        stack.callback(kernel.LocalFree, sid)
        desc = c_void_p()
        sddl = f"O:{sid.value}D:P(A;;FA;;;{sid.value})"
        check(security.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, byref(desc), None))
        stack.callback(kernel.LocalFree, desc)
        attrs = SecurityAttributes(ctypes.sizeof(SecurityAttributes), desc, False)
        handle = kernel.CreateFileW(str(path), 0x40000000, 0, byref(attrs), 1, 0x80, None)
        check(handle != wt.HANDLE(-1).value)
        try:
            flags = wt.DWORD()
            check(kernel.GetVolumeInformationByHandleW(wt.HANDLE(handle), None, 0, None, None,
                                                       byref(flags), None, 0))
            if not flags.value & 8:  # FILE_PERSISTENT_ACLS
                raise PermissionError("Endpoint volume does not support ACLs")
            return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
        except BaseException:
            kernel.CloseHandle(wt.HANDLE(handle))
            raise


class _Endpoint:
    def __init__(self, base, port, device):
        self.path = base / "mcp-endpoint.json"
        self.port = port
        self.device = device
        self.instance = str(uuid4())
        self.token = None
        self.expires = 0

    def rotate(self):
        temp = self.path.with_name(f".mcp-{uuid4()}.tmp")
        expires = time.time() + _LIFETIME
        token = secrets.token_urlsafe(32)
        try:
            with os.fdopen(_private_fd(temp), "w", encoding="utf-8") as stream:
                json.dump(dict(pid=os.getpid(), port=self.port, device=self.device, version=VERSION,
                               instance=self.instance, token=token, expires_at=manifest.iso_time(expires)),
                          stream)
            os.replace(temp, self.path)
            self.token, self.expires = token, expires
        finally:
            temp.unlink(missing_ok=True)

    def close(self):
        self.token = None
        with suppress(OSError, ValueError, RecursionError):
            with manifest.open_file(self.path, (self.path.parent,), None) as stream:
                record = json.loads(stream.read(1024))
            if isinstance(record, dict) and record.get("instance") == self.instance:
                self.path.unlink()

    def authorized(self, request, c):
        headers = request.headers
        expected = {"host": f"127.0.0.1:{self.port}", "x-mcp-pid": str(os.getpid()),
                    "x-mcp-version": str(VERSION), "x-mcp-instance": self.instance,
                    "x-mcp-device": self.device}
        auth = headers.getlist("authorization")
        return (self.token is not None and time.time() < self.expires and c.device == self.device
                and "origin" not in headers and not request.scope["query_string"]
                and all(headers.getlist(k) == [v] for k, v in expected.items())
                and len(auth) == 1 and auth[0].isascii()
                and secrets.compare_digest(auth[0], "Bearer " + self.token))


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field")
    return fields


def install_gateway(app: FastAPI, c: Coordinator, base: Path, port: int) -> None:
    if not hasattr(c, "mcp_roots"):
        c.mcp_roots = configured_roots(base)
    original = app.router.lifespan_context
    tools = catalog()

    @asynccontextmanager
    async def lifespan(app):
        async with original(app) as state:
            endpoint = _Endpoint(base, port, c.device)
            app.state.mcp = endpoint

            async def renew():
                while True:
                    await anyio.sleep(_LIFETIME // 2)
                    # If a reader temporarily prevents replacement, never extend the old lease.
                    with suppress(OSError):
                        await anyio.to_thread.run_sync(endpoint.rotate)

            try:
                async with anyio.create_task_group() as tasks:
                    # An unavailable secure file disables MCP without disabling the web UI.
                    with suppress(OSError):
                        endpoint.rotate()
                    tasks.start_soon(renew)
                    yield state
                    tasks.cancel_scope.cancel()
            finally:
                endpoint.close()

    app.router.lifespan_context = lifespan

    def authorized(request):
        endpoint = getattr(app.state, "mcp", None)
        return endpoint and endpoint.authorized(request, c)

    @app.get(CATALOG)
    async def get_catalog(request: Request):
        if not authorized(request):
            return Response(status_code=403)
        return JSONResponse(tools, headers={"Cache-Control": "no-store"})

    @app.post(CALL)
    async def call(request: Request):
        if not authorized(request):
            return Response(status_code=403)
        headers = request.headers
        lengths = headers.getlist("content-length")
        if (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit()
                or len(lengths[0]) > 8 or int(lengths[0]) > MAX_SHEET or "transfer-encoding" in headers):
            return Response(status_code=413)
        length = int(lengths[0])
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > length:
                return Response(status_code=413)
            body.extend(part)
        if not authorized(request):
            return Response(status_code=403)
        try:
            payload = json.loads(body, object_pairs_hook=_unique_fields)
            if len(body) != length or not isinstance(payload, dict) or payload.keys() != {"name", "arguments"}:
                raise ValueError
            answer = await invoke(c, payload["name"], payload["arguments"])
            return JSONResponse(answer, headers={"Cache-Control": "no-store"})
        except (ValueError, RecursionError):
            return Response(status_code=422)
