"""Exercise both SDK processes outside the native engine environment."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys


async def sdk_client():
    # Only the SDK child runs this function.
    from jsonschema import Draft202012Validator
    from mcp import ClientSession, McpError, StdioServerParameters, types
    from mcp.client.stdio import stdio_client

    script, endpoint, package, device, port, root = sys.argv[1:]
    params = StdioServerParameters(command=sys.executable,
                                   args=["-I", "-B", "-X", "utf8", script, endpoint, package, device, port],
                                   env={"HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""})
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        await client.initialize()
        tools = (await client.list_tools()).tools
        assert len(tools) == len({t.name for t in tools}) == 19
        for tool in tools:
            Draft202012Validator.check_schema(tool.inputSchema)
            Draft202012Validator.check_schema(tool.outputSchema)
            assert tool.annotations.readOnlyHint == (tool.side_effect == "read")
            assert tool.description

        async def call(name, **args):
            result = await client.call_tool(name, args)
            assert result.structuredContent["ok"] is not result.isError
            assert result.content[0].text
            return result.structuredContent

        for name, args in (("get_batch", {"unexpected": "SECRET"}), ("SECRET", {})):
            try:
                await client.call_tool(name, args)
            except McpError as exc:
                assert exc.error.code == -32602 and "SECRET" not in str(exc)
            else:
                raise AssertionError("invalid call accepted")
        missing = await call("get_batch", batch_id="missing")
        assert missing["error"]["code"] == "NOT_FOUND"
        manifest = (await call("scan_directory", root=root))["data"]
        assert manifest["summary"]["groups"][0]["title"] == "中文剧"
        plan = (await call("preview_batch", manifest_id=manifest["manifest_id"]))["data"]
        start = await call("start_batch", plan_id=plan["plan_id"], request_id="key")
        batch = start["data"]["batch_id"]
        assert await call("start_batch", plan_id=plan["plan_id"], request_id="key") == start
        wait_id = client._request_id
        waiting = asyncio.create_task(client.call_tool(
            "wait_batch", dict(batch_id=batch, after_revision=999, timeout_s=60)))
        async with asyncio.timeout(6):
            while not Path(root, "waiting").exists():
                await asyncio.sleep(.05)
            await client.send_notification(types.ClientNotification(types.CancelledNotification(
                params=types.CancelledNotificationParams(requestId=wait_id))))
            try:
                await waiting
            except McpError as exc:
                assert "cancel" in str(exc).lower()
            else:
                raise AssertionError("wait completed without cancellation")
            detail = await call("get_batch", batch_id=batch)
            assert detail["data"]["batch_id"] == batch and detail["data"]["state"] == "partial"
            assert "PARTIAL_DELIVERY" in detail["warnings"]
        denied = await call("preview_batch", manifest_id=manifest["manifest_id"],
                            retry_policy=dict(service_retries=0))
        failed = await call("start_batch", plan_id=denied["data"]["plan_id"], request_id="no-retry")
        assert failed["error"]["code"] == "RETRY_EXHAUSTED"
        assert (await call("list_batches"))["data"]["items"][0]["batch_id"] == batch
        (Path(root) / "switch").touch()
        assert (await call("list_batches"))["error"]["code"] == "DEVICE_MISMATCH"
        print(batch)


def test_stdio_real_client(tmp_path):
    import msvcrt
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread

    from tools import maac
    from workbench import batch_view, mcp_contract, mcp_gateway
    from workbench.tests.test_control import fixture, ok

    host = maac.Workbench(tmp_path)
    host.home.mkdir(parents=True)
    package = "desk_ui_0123456789abcdef"
    c, _ = fixture(host.home, ok)
    root = tmp_path / "素材"
    (root / "中文剧").mkdir(parents=True)
    for n in (1, 2):
        (root / "中文剧" / f"ep{n}.mp4").write_bytes(b"0000ftyp" + bytes([n]))
    c.mcp_roots = (root,)
    cancelled = Event()
    requests = []
    tokens = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, data, status=200):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def auth(self):
            assert self.headers["Authorization"] == "Bearer " + endpoint.token
            assert self.headers["X-MCP-Instance"] == endpoint.instance
            assert self.headers["X-MCP-Device"] == c.device
            assert self.headers["X-MCP-Pid"] == str(os.getpid()) and self.headers["X-MCP-Version"] == "1"

        def do_GET(self):
            if self.path == "/api/services":
                self.reply(dict(package=package, device=c.device, switching=(root / "switch").exists(),
                                api_key=dict(configured=False)))
            else:
                assert self.path == mcp_gateway.CATALOG
                self.auth()
                self.reply(mcp_contract.catalog())

        def do_POST(self):
            self.auth()
            assert self.path == mcp_gateway.CALL
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            name, args = body["name"], body["arguments"]
            requests.append((name, args))
            if name == "wait_batch":
                (root / "waiting").touch()
                self.connection.settimeout(8)
                if not self.connection.recv(1):
                    cancelled.set()
                return
            if args.get("request_id") == "no-retry":
                return
            answer = asyncio.run(mcp_gateway.invoke(c, name, args))
            if name == "start_batch" and requests.count((name, args)) == 1:
                assert answer["ok"]
                endpoint.rotate()
                tokens.append(endpoint.token)
                return  # Lose the committed receipt and rotate credentials.
            if name == "get_batch" and answer["ok"]:
                answer["data"]["state"] = "partial"
                answer["warnings"].append("PARTIAL_DELIVERY")
            self.reply(answer)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as api, host.lock.open("a+b") as lock:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        port = api.server_port
        (host.runtime / "service-test.out").write_text(f"http://127.0.0.1:{port}\nControl PID {os.getpid()}\n")
        endpoint = mcp_gateway._Endpoint(host.home, port, c.device)
        endpoint.rotate()
        tokens.append(endpoint.token)
        thread = Thread(target=api.serve_forever, daemon=True)
        thread.start()
        try:
            sdk = Path(os.environ.get("MAAC_TEST_SDK_PYTHON", maac.SDK_PYTHON))
            run = subprocess.run([sdk, "-I", "-B", "-X", "utf8", __file__, maac.SDK_SCRIPT, endpoint.path,
                                  package, c.device, str(port), root], capture_output=True, timeout=55,
                                 encoding="utf8")
            assert run.returncode == 0, run.stderr
            assert not run.stderr and all(token not in run.stdout for token in tokens)
            assert cancelled.wait(2)
            first = next(i for i, pair in enumerate(requests) if pair[0] == "start_batch")
            assert requests[first+1:first+3] == [("list_batches", {"request_id": "key"}), requests[first]]
            assert sum(args.get("request_id") == "no-retry" for _, args in requests) == 1
            batch, = batch_view.query(c.db, "list_batches", {})["items"]
            assert batch["batch_id"] == run.stdout.strip() and thread.is_alive()
        finally:
            api.shutdown()
            endpoint.close()
            thread.join()


def test_cli_diagnostics(capsys):
    import pytest
    from tools import maac

    with pytest.raises(SystemExit):
        maac.parse(["mcp", "--unexpected", "SECRET"])
    captured = capsys.readouterr()
    assert not captured.out and captured.err and "SECRET" not in captured.err


async def sdk_faults(script, endpoint, catalog, *, crash):
    import importlib.util
    from unittest.mock import patch

    import httpx

    spec = importlib.util.spec_from_file_location("bridge", script)
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    delays, calls = [], []
    real_client = httpx.AsyncClient

    def transport(request):
        assert request.url.host == "127.0.0.1"
        if request.method == "GET":
            return httpx.Response(200, json=json.loads(catalog.read_bytes()))
        body = json.loads(request.content)
        name, args = body["name"], body["arguments"]
        calls.append((name, args))
        if name == "start_batch" and crash:
            os._exit(88)  # Terminate the SDK child during dispatch, before any cleanup can run.
        if name == "start_batch" and args["request_id"] == "cancel-key":
            raise asyncio.CancelledError
        if name == "wait_batch":
            assert request.extensions["timeout"]["read"] > 60
        if name == "list_batches":
            if args.get("query") == "down":
                return httpx.Response(307, headers={"Location": "http://example.invalid/"})
            return httpx.Response(200, json=dict(ok=True, warnings=[], error=None,
                                                 data=dict(items=[], next_cursor=None)))
        if name == "preview_batch":
            raise httpx.ConnectError("down")
        raise httpx.ReadError("lost reply")

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(transport), **kwargs)

    async def sleep(delay):
        delays.append(delay)

    async def call(name, **args):
        result = await bridge.call_local(endpoint, name, args)
        return None if result["ok"] else result["error"]["code"]

    with (patch.object(bridge._Local, "_record",
                       return_value=dict(pid=1, port=8100, device="gpu", instance="id", version=1, token="dummy")),
          patch.object(httpx, "AsyncClient", client), patch.object(asyncio, "sleep", sleep)):
        if crash:
            await call("start_batch", plan_id="private-plan", request_id="crashed-key")
            raise AssertionError("fault injection missed")
        assert await call("list_batches", query="down") == "RETRY_EXHAUSTED"
        assert len(calls) == 4 and delays == [2, 5, 15]
        bridge._local.cache_clear()  # A fresh client seeing the catalog alone cannot reset a broken call route.
        assert await call("list_batches", query="down") == "RETRY_EXHAUSTED"
        assert len(calls) == 5 and delays == [2, 5, 15]
        assert await call("list_batches") is None
        delays.clear()
        with patch.object(bridge._Local, "_record", side_effect=RuntimeError("HTTP 503")):
            assert await call("list_batches") == "RETRY_EXHAUSTED"
            assert delays == [2, 5, 15]
        assert await call("list_batches") is None
        delays.clear()
        assert await call("preview_batch", manifest_id="id", retry_policy={"service_retries": 1}) == "RETRY_EXHAUSTED"
        assert delays == [2]
        assert await call("list_batches") is None
        calls.clear()
        assert await call("start_batch", plan_id="id", request_id="same") == "SUBMISSION_UNKNOWN"
        assert calls == [("start_batch", {"plan_id": "id", "request_id": "same"}),
                         ("list_batches", {"request_id": "same"})]
        try:
            await call("start_batch", plan_id="private-plan", request_id="cancel-key")
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("cancellation not delivered")
        zero = dict(manifest_id="private-manifest", series_id="id", request_id="no-budget-key",
                    retry_policy={"service_retries": 0})
        assert await call("import_series", **zero) == "RETRY_EXHAUSTED"
        bridge._local.cache_clear()
        calls.clear()
        for key in ("same", "cancel-key", "crashed-key"):
            assert await call("start_batch", plan_id="id" if key == "same" else "private-plan",
                              request_id=key) == "SUBMISSION_UNKNOWN"
        assert await call("import_series", **zero) == "SUBMISSION_UNKNOWN"
        assert calls == [("list_batches", {"request_id": key})
                         for key in ("same", "cancel-key", "crashed-key", "no-budget-key")]
        calls.clear()
        results = await asyncio.gather(*(call("start_batch", plan_id="private-plan", request_id="parallel-key")
                                         for _ in range(2)))
        assert results == ["SUBMISSION_UNKNOWN"] * 2
        assert sum(name == "start_batch" for name, _ in calls) == 1
        for path in endpoint.parents[1].glob("mcp-stdio*"):
            assert all(secret not in path.read_bytes() for secret in
                       (b"same", b"cancel-key", b"crashed-key", b"no-budget-key", b"parallel-key", b"private-"))
        assert await call("list_batches") is None
        delays.clear()
        assert await call("wait_batch", batch_id="id", after_revision=0, timeout_s=60) == "RETRY_EXHAUSTED"
        assert delays == [2, 5, 15]


def test_fault_budget(tmp_path):
    from tools import maac
    from workbench import mcp_contract

    home = tmp_path / "runtime/desk-v1"
    home.mkdir(parents=True)
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps(mcp_contract.catalog()))
    sdk = Path(os.environ.get("MAAC_TEST_SDK_PYTHON", maac.SDK_PYTHON))
    cmd = [sdk, "-I", "-B", "-X", "utf8", __file__, "--faults", maac.SDK_SCRIPT, home / "mcp-endpoint.json", catalog]
    assert subprocess.run([*cmd, "--crash"], timeout=20).returncode == 88
    run = subprocess.run(cmd, capture_output=True, timeout=20, encoding="utf8")
    assert run.returncode == 0, run.stderr
    assert not run.stdout and not run.stderr


if __name__ == "__main__":
    if sys.argv[1] == "--faults":
        asyncio.run(sdk_faults(*map(Path, sys.argv[2:5]), crash="--crash" in sys.argv))
    else:
        asyncio.run(sdk_client())
