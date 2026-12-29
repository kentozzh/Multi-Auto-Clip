"""Local MCP server for maac. Run only in the isolated SDK environment."""
import asyncio
from contextlib import contextmanager
from functools import lru_cache
import hashlib
from http.client import HTTPException
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
from uuid import uuid4

import httpx
from jsonschema import Draft202012Validator
from mcp import McpError, types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from referencing import Registry


# -I excludes the script directory. Load only the launcher's stdlib checks.
_spec = importlib.util.spec_from_file_location("maac", Path(__file__).resolve().with_name("maac.py"))
maac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(maac)
_BACKOFF = (2, 5, 15)
_ERRORS = {
    "DEVICE_MISMATCH": ("设备库不匹配", "stop"),
    "SERVICE_UNAVAILABLE": ("工作台暂不可用", "get_system_status"),
    "RETRY_EXHAUSTED": ("重试已用尽", "get_report"),
    "SUBMISSION_UNKNOWN": ("提交回执待核实", "reconcile"),
}


def _failure(code):
    message, action = _ERRORS[code]
    return dict(ok=False, data=None, warnings=[],
                error=dict(code=code, message=message, next_action=action, retryable=False, refs={}))


def _invalid():
    return McpError(types.ErrorData(code=types.INVALID_PARAMS, message="工具或参数无效"))


class _Mismatch(Exception):
    pass


class _Disconnected(Exception):
    def __init__(self, uncertain=False):
        self.uncertain = uncertain


@contextmanager
def _state(endpoint):
    """Serialize SDK clients outside the workbench libraries. Never hold this lock over HTTP."""
    import msvcrt

    base = endpoint.parents[1]
    path = base / "mcp-stdio.json"
    with (base / "mcp-stdio.lock").open("a+b") as lock:
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        raw = path.read_bytes() if path.exists() else b'{"plans": {}, "used": 0}'
        state = json.loads(raw)
        yield state
        data = json.dumps(state).encode("ascii")
        if raw == data:
            return
        temp = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            with temp.open("xb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _pending(endpoint, key, *, release=None):
    """Reserve before sending. A delayed cleanup cannot erase a newer reservation."""
    with _state(endpoint) as state:
        pending = state.setdefault("pending", {})
        if release is not None:
            if pending.get(key) == release:
                del pending[key]
            return
        if key in pending:
            return pending[key], False
        pending[key] = uuid4().hex
        return pending[key], True


def _budget(endpoint, *, plan=None, save=None, retry=None, healthy=False):
    with _state(endpoint) as state:
        plans = state["plans"]
        if plan is not None:
            return min(3, plans.get(plan, [3])[0])
        used = state["used"]
        delay = None
        if retry is not None:
            state["limit"] = min(retry, state.get("limit", 3))
            if used < state["limit"]:
                delay = _BACKOFF[used]
                state["used"] += 1
        if healthy:
            if not used and state.get("limit", 3) == 3 and save is None:
                return
            state.update(used=0, limit=3)
        if save is not None:
            ref, limit = save
            now = time.time()
            state["plans"] = {k: v for k, v in plans.items() if v[1] > now}
            state["plans"][ref] = [limit, now + 86400]
        return delay


class _Local:
    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.expected = None
        self.tools = {}

    def _record(self):
        record = maac.read_mcp_record(self.endpoint)
        if self.expected and self.expected[1:] != (record["device"], record["port"]):
            raise _Mismatch
        app = maac.Workbench(self.endpoint.parents[2])
        if app.current() != (record["port"], record["pid"]) or maac.listener_pid(record["port"]) != record["pid"]:
            raise _Disconnected
        profile = app.running, app.running_device, app.running_port
        if (app.status.get("switching") or app.status.get("device") != record["device"]
                or app.status.get("package") != app.running or not re.fullmatch("desk_ui_[0-9a-f]{16}", app.running)
                or self.expected and self.expected != profile):
            raise _Mismatch
        self.expected = profile
        return record

    async def _request(self, name=None, args=None):
        try:
            record = await asyncio.to_thread(self._record)
        except (OSError, HTTPException, RuntimeError, ValueError, TypeError, AttributeError):
            raise _Disconnected from None
        headers = {"Authorization": "Bearer " + record["token"]}
        headers.update({"X-MCP-" + k: str(record[k]) for k in ("pid", "instance", "device", "version")})
        url = f"http://127.0.0.1:{record['port']}/internal/mcp/"
        timeout = args.get("timeout_s", 20) + 10 if name == "wait_batch" else 60
        try:
            async with httpx.AsyncClient(headers=headers, trust_env=False, follow_redirects=False,
                                         timeout=httpx.Timeout(timeout, connect=5)) as client:
                if name is None:
                    reply = await client.get(url + "catalog")
                else:
                    reply = await client.post(url + "call", json={"name": name, "arguments": args})
            if reply.status_code in (413, 422):
                raise _invalid()
            if reply.status_code != 200:
                raise _Disconnected(reply.status_code not in (403, 409))
            data = reply.json()
            if name is None:
                tools = {t["name"]: types.Tool.model_validate(t) for t in data}
                if len(tools) != len(data) or len(tools) != 19:
                    raise ValueError
                return tools
            if not _valid(data, self.tools[name].outputSchema):
                raise ValueError
            return data
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise _Disconnected from None
        except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError):
            raise _Disconnected(uncertain=True) from None

    async def _write(self, name, args):
        key = hashlib.sha256(args["request_id"].encode("ascii")).hexdigest()
        ticket, first = await asyncio.to_thread(_pending, self.endpoint, key)
        if not first:
            original = await self._request("list_batches", {"request_id": args["request_id"]})
            if not original["ok"] or not original["data"]["items"]:
                return _failure("SUBMISSION_UNKNOWN")

        # Leave the marker on cancellation, process exit or any uncertain transport failure.
        try:
            result = await self._request(name, args)
        except (_Mismatch, McpError, _Disconnected) as exc:
            if first and not getattr(exc, "uncertain", False):
                await asyncio.to_thread(_pending, self.endpoint, key, release=ticket)
            raise
        if result["ok"] or (first and result["error"]["code"] not in ("SUBMISSION_UNKNOWN", "INTERNAL_ERROR")):
            await asyncio.to_thread(_pending, self.endpoint, key, release=ticket)
        return result

    async def connect(self, name=None, args=None, limit=3):
        """One shared fault budget. A successful lookup alone cannot reset a failing write."""
        for attempt in range(limit + 1):
            try:
                if name and self.tools[name].side_effect == "write":
                    result = await self._write(name, args)
                else:
                    result = await self._request(name, args)
                save = None
                if name is None:
                    self.tools = result
                    return result  # Discovery alone does not verify the call route.
                if name == "preview_batch" and result["ok"] and limit < 3 and "cursor" not in args:
                    save = result["data"]["plan_id"], limit
                await asyncio.to_thread(_budget, self.endpoint, healthy=True, save=save)
                return result
            except _Mismatch:
                return _failure("DEVICE_MISMATCH")
            except _Disconnected as exc:
                if name and exc.uncertain:
                    if self.tools[name].side_effect == "snapshot":
                        # An unkeyed snapshot might already exist. Never duplicate it automatically.
                        return _failure("SERVICE_UNAVAILABLE")
                if limit and attempt == limit:
                    break
                delay = await asyncio.to_thread(_budget, self.endpoint, retry=limit)
                if delay is None:
                    break
                await asyncio.sleep(delay)
        return _failure("RETRY_EXHAUSTED")


def _valid(value, schema):
    # Reject external references, even for schemas supplied by the local service.
    return Draft202012Validator(schema, registry=Registry()).is_valid(value)


@lru_cache(maxsize=1)
def _local(endpoint):
    return _Local(endpoint)


async def call_local(endpoint: Path, name: str, args: dict) -> dict:
    local = _local(endpoint)
    policy = args.get("retry_policy", {})
    limit = policy.get("service_retries", 3) if isinstance(policy, dict) else None
    if type(limit) is not int or not 0 <= limit <= 3:
        raise _invalid()
    if name == "start_batch" and isinstance(args.get("plan_id"), str):
        limit = await asyncio.to_thread(_budget, endpoint, plan=args["plan_id"])
    if not local.tools:
        result = await local.connect(limit=limit)
        if not local.tools:
            return result
    tool = local.tools.get(name)
    if tool is None or not _valid(args, tool.inputSchema):
        raise _invalid()
    return await local.connect(name, args, limit)


async def _serve(endpoint):
    server = Server("maac")

    @server.list_tools()
    async def tools():
        local = _local(endpoint)
        try:
            if not local.tools:
                await local.connect()
            if local.tools:
                return list(local.tools.values())
        except Exception:
            pass
        raise McpError(types.ErrorData(code=types.INTERNAL_ERROR, message="无法获取工作台工具"))

    async def call(req):
        try:
            result = await call_local(endpoint, req.params.name, req.params.arguments or {})
            if result["ok"]:
                summary = req.params.name + " 成功"
                if result["warnings"]:
                    summary += "，" + "、".join(result["warnings"])
            else:
                summary = result["error"]["message"]
            return types.ServerResult(types.CallToolResult(
                content=[types.TextContent(type="text", text=summary)],
                structuredContent=result, isError=not result["ok"]))
        except McpError:
            raise
        except Exception:
            raise McpError(types.ErrorData(code=types.INTERNAL_ERROR, message="工作台调用失败")) from None

    # The SDK decorator embeds rejected argument values in text errors. Use the SDK
    # request handler directly so invalid parameters remain sanitized JSON-RPC errors.
    server.request_handlers[types.CallToolRequest] = call
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def run_stdio(endpoint: Path) -> int:
    logging.disable(logging.CRITICAL)  # SDK validation diagnostics can include raw request bodies.
    try:
        asyncio.run(_serve(endpoint))
        return 0
    except (Exception, KeyboardInterrupt):
        print("maac mcp 通信中断。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if len(sys.argv) != 5 or not sys.argv[4].isascii() or not re.fullmatch("[0-9]{1,5}", sys.argv[4]):
        sys.exit("请通过 maac mcp 启动。")
    endpoint = Path(sys.argv[1])
    _local(endpoint).expected = sys.argv[2], sys.argv[3], int(sys.argv[4])
    sys.exit(run_stdio(endpoint))
