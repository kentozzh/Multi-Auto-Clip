import json
import os
import subprocess
import time
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from workbench import batch_import, hardware, mcp_contract
from workbench.control import Coordinator
from workbench.ledger import Ledger
from workbench.tests.test_batch_sheet import ADDRESS, HEADERS, SIGNATURE
from workbench.tests.test_control import fixture, ok
from workbench.tests.test_hardware import machine
from workbench.web import create

URL = "http://127.0.0.1:8100"
CATALOG = "/internal/mcp/catalog"
CALL = "/internal/mcp/call"


def headers(record):
    return {"Authorization": "Bearer " + record["token"],
            **{"X-MCP-" + k: str(record[k]) for k in ("instance", "pid", "device", "version")}}


def endpoint(base):
    path = base / "mcp-endpoint.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["pid"] == os.getpid() and record["port"] == 8100 and record["version"] == 1
    assert len(record["token"]) >= 43 and datetime.fromisoformat(record["expires_at"]).timestamp() > time.time()
    return record


def test_authenticated_tool_matrix(tmp_path, monkeypatch):
    calls = []

    def engine(req):
        calls.append((req.method, req.url.path))
        return ok(req)

    c, _ = fixture(tmp_path / "db", engine)
    root = tmp_path / "media"
    (root / "中文剧").mkdir(parents=True)
    for name in ("中文剧/ep1", "中文剧/ep2", "loose"):
        (root / (name + ".mp4")).write_bytes(b"0000ftyp" + name.encode())
    (c.db.root / "mcp-config.json").write_text(json.dumps({"roots": [str(root)]}))
    book = Workbook()
    book.active.append(HEADERS)
    book.active.append(("sheet", 1, ADDRESS))
    book.save(root / "test.xlsx")
    monkeypatch.setattr(hardware, "sample", machine)
    app = create(c, tmp_path / "output", 8100)
    with TestClient(app, base_url=URL) as api:
        assert api.get(CATALOG).status_code == 403
        record = endpoint(c.db.root)
        auth = headers(record)
        catalog = api.get(CATALOG, headers=auth).json()
        assert catalog == mcp_contract.catalog()
        names = {tool["name"] for tool in catalog}
        assert len(names) == len(catalog) == 19
        visited = set()

        def call(name, **args):
            reply = api.post(CALL, json=dict(name=name, arguments=args), headers=auth)
            assert reply.status_code == 200
            assert SIGNATURE not in reply.text and record["token"] not in reply.text
            result = reply.json()
            assert result["ok"], result
            assert result == mcp_contract.result(result["data"], result["warnings"], None, name=name)
            visited.add(name)
            return result["data"]

        status = call("get_system_status")
        assert status["engines"] == dict(a=True, b=True) and status["resources"]["machine"]["disk"]
        assert calls == [("GET", "/internal/ready"), ("GET", "/api/editing-strategies"),
                         ("GET", "/internal/ready")]
        m = call("scan_directory", root=str(root))
        ref = m["manifest_id"]
        group = m["summary"]["groups"][0]
        files = call("get_manifest", manifest_id=ref, view="files")
        loose = next(f for f in files["items"] if f["relative_path"] == "loose.mp4")
        repaired = call("validate_manifest", manifest_id=ref, groups=[dict(
            title="one", episodes=[dict(index=1, file_ref=loose["file_ref"])])])
        assert repaired["group_count"] == 2
        plan = call("preview_batch", manifest_id=ref)
        start = dict(plan_id=plan["plan_id"], request_id="start")
        for bad in ({"x-workbench": "1"}, auth | {"host": "localhost:8100"},
                    auth | {"origin": URL}, auth | {"origin": "null"},
                    auth | {"Authorization": "Bearer fake"}, auth | {"X-MCP-instance": str(uuid4())},
                    auth | {"X-MCP-version": "0"}, auth | {"X-MCP-device": "cpu"},
                    auth | {"X-MCP-pid": "0"}):
            assert api.get(CATALOG, headers=bad).status_code == 403
            denied = api.post(CALL, headers=bad, json=dict(name="start_batch", arguments=start))
            assert denied.status_code == 403 and record["token"] not in denied.text
        assert not call("list_batches")["items"]
        batch = call("start_batch", **start)["batch_id"]
        assert call("get_batch", batch_id=batch)["batch_id"] == batch
        assert call("wait_batch", batch_id=batch, after_revision=0)["changed"]
        task = call("list_tasks", batch_id=batch)["items"][0]["task_id"]
        assert call("get_task", task_id=task)["state"] == "queued"
        assert not call("list_outputs", scope={"batch_id": batch})["items"]
        assert call("recommend_outputs", task_id=task, variant="mix", count=3)["shortfall"] == 3
        assert not call("get_report", scope={"batch_id": batch})["final"]
        single = call("import_series", manifest_id=ref, series_id=group["series_id"], request_id="one")
        task = single["task_id"]
        monkeypatch.setattr(batch_import.intake, "probe", lambda *_: 2)
        for _ in range(3):
            batch_import.import_step(c, task, c.mcp_roots, time.time())
        fingerprint = call("get_task", task_id=task)["fingerprint"]
        assert call("start_series", task_id=task, fingerprint=fingerprint,
                    request_id="produce")["batch_id"] == single["batch_id"]
        sheet = call("parse_sheet", path=str(root / "test.xlsx"))
        remote = call("import_series", manifest_id=sheet["manifest_id"], request_id="sheet",
                      series_id=sheet["summary"]["groups"][0]["series_id"])

        def interrupted(*args, **kwargs):
            raise SystemExit

        monkeypatch.setattr(batch_import, "remote", interrupted)
        with pytest.raises(SystemExit):
            batch_import.import_step(c, remote["task_id"], c.mcp_roots, time.time())
        c.db.recover()
        issue, = call("list_issues", batch_id=remote["batch_id"])["items"]
        recovered = call("recover_issue", issue_id=issue["issue_id"], expected_revision=issue["revision"],
                         action="retry_transfer", request_id="retry")
        assert recovered["revision"] > issue["revision"]
        assert visited == names
        assert all(method == "GET" for method, _ in calls)
    assert not (c.db.root / "mcp-endpoint.json").exists()


def test_setup_only_and_rotation(tmp_path, monkeypatch):
    c = Coordinator(None, {}, {}, None)
    c.device = "cpu"
    key = SimpleNamespace(status=lambda: dict(configured=False, value="FAKE_KEY"))
    monkeypatch.setattr(hardware, "sample", machine)
    app = create(c, None, 8100, api_key=key, base=tmp_path)
    with TestClient(app, base_url=URL) as api:
        old = headers(endpoint(tmp_path))
        assert len(api.get(CATALOG, headers=old).json()) == 19
        reply = api.post(CALL, json=dict(name="get_system_status", arguments={}), headers=old)
        status = reply.json()["data"]
        assert status["device"] == "cpu" and not any(status["engines"].values())
        assert not any(status["keys_configured"].values()) and "FAKE_KEY" not in reply.text
        assert "KEY_NOT_CONFIGURED" in status["blockers"]
        reply = api.post(CALL, json=dict(name="list_batches", arguments={}), headers=old)
        assert reply.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert not (tmp_path / "mcp-endpoint.json").exists()
    with TestClient(app, base_url=URL) as api:
        current = headers(endpoint(tmp_path))
        assert old["Authorization"] != current["Authorization"]
        assert api.get(CATALOG, headers=old).status_code == 403
        assert api.get(CATALOG, headers=current).status_code == 200
        app.state.mcp.rotate()
        new = headers(endpoint(tmp_path))
        assert current["X-MCP-instance"] == new["X-MCP-instance"]
        assert api.get(CATALOG, headers=current).status_code == 403
        assert api.get(CATALOG, headers=new).status_code == 200
        app.state.mcp.expires = 0
        assert api.get(CATALOG, headers=new).status_code == 403


def test_endpoint_acl_and_shared_base(tmp_path):
    c = Coordinator(Ledger(tmp_path / "desk-cpu"), {}, {}, None)
    c.device = "cpu"
    app = create(c, tmp_path / "out", 8100, base=tmp_path)
    with TestClient(app, base_url=URL):
        assert endpoint(tmp_path)["device"] == "cpu"
        assert not (c.db.root / "mcp-endpoint.json").exists()
        path = tmp_path / "mcp-endpoint.json"
        if os.name == "nt":
            check = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
                $ErrorActionPreference = 'Stop'
                $acl = [System.IO.File]::GetAccessControl($env:TEST_ENDPOINT)
                $sid = [System.Security.Principal.SecurityIdentifier]
                $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
                $rules = $acl.GetAccessRules($true, $true, $sid)
                if (!$acl.AreAccessRulesProtected -or $acl.GetOwner($sid) -ne $user -or
                    $rules.Count -ne 1 -or $rules[0].IdentityReference -ne $user -or
                    $rules[0].AccessControlType -ne 'Allow') { exit 1 }
                """], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                env=dict(os.environ, TEST_ENDPOINT=str(path)))
            assert not check.returncode, (check.stdout, check.stderr)
        else:
            assert path.stat().st_mode & 0o777 == 0o600


def test_acl_failure_disables_gateway_only(tmp_path, monkeypatch):
    c = Coordinator(Ledger(tmp_path), {}, {}, None)

    def unavailable(path):
        raise PermissionError("ACL unavailable")

    monkeypatch.setattr("workbench.mcp_gateway._private_fd", unavailable)
    app = create(c, tmp_path / "out", 8100)
    with TestClient(app, base_url=URL) as api:
        assert not (tmp_path / "mcp-endpoint.json").exists()
        assert api.get(CATALOG).status_code == 403
        assert api.get("/api/services").status_code == 200


def test_validation_shutdown_and_sanitization(tmp_path, monkeypatch):
    c = Coordinator(Ledger(tmp_path), {}, {}, None)
    app = create(c, tmp_path / "out", 8100)
    with TestClient(app, base_url=URL) as api:
        record = endpoint(tmp_path)
        auth = headers(record)
        body = dict(name="list_batches", arguments={})
        assert api.post("/api/new", json={}, headers=auth).status_code == 403
        for data in (body | {"url": ADDRESS}, {"name": "list_batches"},
                     dict(name="get_task", arguments=dict(task_id="a", url=ADDRESS)),
                     dict(name=ADDRESS, arguments={}), dict(name="list_batches", arguments=None)):
            response = api.post(CALL, json=data, headers=auth)
            assert response.status_code == 422 and SIGNATURE not in response.text
        assert api.post(CALL, json=body, headers=auth | {"Content-Length": "5242881"}).status_code == 413
        assert api.post(CALL, json=body, headers=auth | {"Content-Length": "2"}).status_code == 413
        duplicate = '{"name":"list_tasks","name":"list_batches","arguments":{}}'
        assert api.post(CALL, content=duplicate, headers=auth).status_code == 422
        assert api.post(CALL + "?url=ignored", json=body, headers=auth).status_code == 403
        denied = api.post(CALL, json=dict(name="scan_directory", arguments=dict(root=str(tmp_path))),
                          headers=auth)
        assert denied.json()["error"]["code"] == "ACCESS_DENIED"

        idle = []

        def broken(*args):
            idle.append(app.state.begin_shutdown())
            raise RuntimeError("FAKE_KEY " + record["token"] + " " + ADDRESS)

        monkeypatch.setattr("workbench.batch_view.query", broken)
        response = api.post(CALL, json=body, headers=auth)
        assert idle == [False]
        assert response.json()["error"]["code"] == "INTERNAL_ERROR"
        assert all(term not in response.text for term in ("FAKE_KEY", "Traceback", SIGNATURE, record["token"]))
        c.next_device = "cpu"
        assert api.post(CALL, json=body, headers=auth).status_code == 409
        c.next_device = None
        assert app.state.begin_shutdown()
        assert api.post(CALL, json=body, headers=auth).status_code == 409
