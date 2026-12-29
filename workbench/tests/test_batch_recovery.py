import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from workbench.batch_claims import reserve
from workbench.batch_dispatch import dispatch_step
from workbench.batch_recovery import recover_issue, recovery_step
from workbench.batch_store import StoreError
from workbench.ledger import Ledger
from workbench.mcp_contract import result
from workbench.tests.test_batch_claims import setup
from workbench.tests.test_batch_commands import concurrently
from workbench.tests.test_batch_dispatch import engine


def row(c, sql, *args):
    with c.db.tx(False) as con:
        return con.execute(sql, args).fetchone()


def lost(c, make, count, matches=0, crash=False):
    task = make(count, highlights={"variants": []})
    posts = []
    replies = engine(c, posts)
    dispatch_step(c, task, 120)
    send = c.clients["a"].send
    checks = []

    def route(req, **kwargs):
        path = req.url.path
        if path == "/api/batches":
            checks.append(path)
            items = [dict(batch_id=f"job{i+1}") for i in range(matches)]
            return httpx.Response(200, json=dict(batches=items, total=matches), request=req)
        response = send(req, **kwargs)
        if path in ("/jobs", "/batches"):
            reply = replies[path + "/job1"]
            reply["created_at"] = datetime.now(timezone.utc).isoformat()
            if matches > 1:
                replies[path + "/job2"] = dict(reply, batch_id="job2")
            if crash:
                raise SystemExit
            raise httpx.ReadTimeout("lost")
        return response

    c.clients["a"].send = route
    if crash:
        with pytest.raises(SystemExit):
            c.step(130)
    else:
        c.step(130)
    c.db = Ledger(c.db.root)
    c.db.recover()
    return task, posts, checks, replies


@pytest.mark.parametrize("count,matches,crash", [(1, 0, True), (None, 0, False), (None, 2, True),
                                                 (None, 1, False)])
def test_lost_receipt_never_posts_twice(tmp_path, count, matches, crash):
    c, make = setup(tmp_path)
    task, posts, checks, replies = lost(c, make, count, matches, crash)
    for now in range(135, 181):
        recovery_step(c, now)
        c.step(now)
    assert len(posts) == 1
    op = reserve(c, task, 185)[0]
    if matches == 1:
        assert op["state"] == "verifying" and op["origin"]["batch"] == "job1"
        assert len(checks) == 1
    else:
        assert op["state"] == "unknown" and op["work_key"]
        assert row(c, "SELECT state FROM mcp_tasks WHERE id=?", task)[0] == "blocked"
        issue = row(c, "SELECT * FROM mcp_issues WHERE op_id=? AND state='open'", op["id"])
        assert issue["code"] == "SUBMISSION_UNKNOWN" and not json.loads(issue["payload"])["actions"]
        assert op["retry_used"]["reconcile"] == 3
        assert len(checks) == (0 if count else 4)


def test_web_cannot_attach_ambiguous_managed_batch(tmp_path):
    from fastapi.testclient import TestClient
    from workbench.web import create

    c, make = setup(tmp_path)
    task, posts, _, replies = lost(c, make, None, matches=2)
    recovery_step(c, 135)
    op = reserve(c, task, 136)[0]
    path = f"/api/{op['desk_task']}/reconcile/{op['attempt_id']}"
    with TestClient(create(c, tmp_path / "output", 8100), base_url="http://127.0.0.1:8100",
                    headers={"x-workbench": "1"}) as api:
        assert api.post(path).json() == ["job1", "job2"]
        for candidate in ("job1", "job2"):
            assert api.post(path, params={"batch": candidate}).status_code == 422
        attempt, = c.db.view(op["desk_task"])["latest"]
        assert attempt["state"] == "unknown" and attempt["batch"] is None
        assert reserve(c, task, 137)[0]["work_key"] == op["work_key"]
        replies["/batches/job2"]["created_at"] = "2000-01-01T00:00:00Z"
        assert api.post(path, params={"batch": "job1"}).json() == ["job1"]
    assert len(posts) == 1


def action(c, code, name):
    issue = row(c, "SELECT * FROM mcp_issues WHERE state='open' AND code=?", code)
    assert name in json.loads(issue["payload"])["actions"]
    return dict(issue_id=issue["id"], expected_revision=issue["revision"], action=name, request_id=name)


def test_shared_reconcile_and_original_key(tmp_path):
    c, make = setup(tmp_path)
    task, posts, checks, _ = lost(c, make, None)
    recovery_step(c, 130)
    call = action(c, "SUBMISSION_UNKNOWN", "reconcile")
    with pytest.raises(StoreError, match="UNSUPPORTED_OPTIONS"):
        recover_issue(c, dict(call, action="resume"), 130)
    with pytest.raises(ValueError):
        recover_issue(c, dict(call, action="force"), 130)
    first = recover_issue(c, call, 131)
    assert result(first, [], None, name="recover_issue")["ok"]
    assert not recovery_step(c, 131)
    assert len(checks) == 1
    recovery_step(c, 132)
    assert len(checks) == 2
    assert recover_issue(c, call, 133) == first
    with pytest.raises(StoreError, match="IDEMPOTENCY_CONFLICT"):
        recover_issue(c, dict(call, action="resume"), 133)
    with pytest.raises(StoreError, match="REVISION_CONFLICT"):
        recover_issue(c, dict(call, request_id="stale"), 133)
    call = dict(action(c, "SUBMISSION_UNKNOWN", "reconcile"), request_id="race")
    values = concurrently(lambda auto: recovery_step(c, 137) if auto else recover_issue(c, call, 137),
                          True, False)
    assert values[0] and (isinstance(values[1], dict) or values[1] == "REVISION_CONFLICT")
    assert len(checks) == 3 and len(posts) == 1
    assert reserve(c, task, 141)[0]["retry_used"] == {"reconcile": 2}
    c.db = Ledger(c.db.root)
    recovery_step(c, 152)
    issue = row(c, "SELECT * FROM mcp_issues WHERE id=?", call["issue_id"])
    with pytest.raises(StoreError, match="RETRY_EXHAUSTED"):
        recover_issue(c, dict(call, request_id="exhausted", expected_revision=issue["revision"]), 155)


def test_affected_work_and_polling(tmp_path):
    c, make = setup(tmp_path)
    owner, follower, partial = make(1), make(1), make(2)
    posts = []
    replies = engine(c, posts)
    for task in (owner, follower, partial):
        dispatch_step(c, task, 120)
    c.step(123)
    first, high = reserve(c, owner, 125)
    # Simulate simultaneous in-flight work from before a crash.
    assert c.db.claim(high["attempt_id"])
    c.clients["b"] = httpx.Client(base_url="http://b", transport=httpx.MockTransport(
        lambda req: httpx.Response(503)))
    c.db.recover()
    recovery_step(c, 130)
    assert row(c, "SELECT state FROM mcp_tasks WHERE id=?", follower)[0] == "blocked"
    assert row(c, "SELECT state FROM mcp_tasks WHERE id=?", partial)[0] == "blocked"
    blocked = row(c, "SELECT payload FROM mcp_issues WHERE task_id=? AND code='DISPATCH_BLOCKED'", partial)
    assert json.loads(blocked[0])["blocked_by"] == [owner]
    c.step(131)
    assert c.db.view(first["desk_task"])["latest"][0]["state"] == "done"
    assert len(posts) == 1 and replies
    recovery_step(c, 140)
    assert row(c, "SELECT state FROM mcp_tasks WHERE id=?", owner)[0] == "blocked"


def test_resume_after_admission_clears(tmp_path):
    c, make = setup(tmp_path)
    task = make(1, highlights={"variants": []})
    posts = []
    engine(c, posts)
    dispatch_step(c, task, 120)
    c.account_blocked = True
    c.step(125)
    recovery_step(c, 126)
    request = action(c, "ADMISSION_BLOCKED", "resume")
    with pytest.raises(StoreError, match="SERVICE_UNAVAILABLE"):
        recover_issue(c, request, 127)
    c.account_blocked = False
    c.quota = SimpleNamespace(healthy=lambda: False)
    with pytest.raises(StoreError, match="SERVICE_UNAVAILABLE"):
        recover_issue(c, request, 128)
    c.quota = SimpleNamespace(healthy=lambda: True)
    c.step(145)
    assert not posts
    receipt = recover_issue(c, request, 146)
    c.step(165)
    assert len(posts) == 1 and recover_issue(c, request, 180) == receipt
    assert "retry_used" not in reserve(c, task, 165)[0]


@pytest.mark.parametrize("status,retries,total", [(507, 1, 2), (507, 0, 1), (422, 1, 1)])
def test_proven_transient_rejection_only(tmp_path, status, retries, total):
    c, make = setup(tmp_path)
    task = make(1, retries)
    posts = []
    engine(c, posts)
    dispatch_step(c, task, 120)
    send = c.clients["b"].send
    def reject(req, **kwargs):
        reply = send(req, **kwargs)
        if req.url.path == "/batches":
            return httpx.Response(status, request=req)
        return reply
    c.clients["b"].send = reject
    for now in range(125, 145):
        c.step(now)
        recovery_step(c, now)
    first, high = reserve(c, task, 150)
    assert first["state"] == "verifying"
    assert high["state"] == "failed" and high["work_key"]
    assert [side for side, *_ in posts] == ["a"] + ["b"] * total
    assert high.get("retry_used", {}).get("production", 0) == total-1
    attempts = c.db.view(high["desk_task"])["attempts"]
    assert len(attempts) == total and all(a["action"] == "submit" for a in attempts)


def test_transfer_ticket(tmp_path, monkeypatch):
    from workbench import batch_import as imp
    from workbench.tests.test_batch_import import one, sheet, VIDEO

    c, _, manifest = sheet(tmp_path)
    task = one(c, manifest, retries=1)
    def interrupted(*args, **kwargs):
        raise SystemExit
    monkeypatch.setattr(imp, "remote", interrupted)
    with pytest.raises(SystemExit):
        imp.import_step(c, task, (tmp_path,), 105)
    c.db = Ledger(c.db.root)
    c.db.recover()
    request = action(c, "TRANSFER_INTERRUPTED", "retry_transfer")
    recover_issue(c, request, 106)
    c.db = Ledger(c.db.root)
    c.db.recover()
    monkeypatch.setattr(imp, "remote", lambda *a, **kw: (v for v in [VIDEO]))
    monkeypatch.setattr(imp.intake, "probe", lambda *_: 2)
    delays = []
    monkeypatch.setattr(imp, "sleep", delays.append)
    assert imp.import_step(c, task, (tmp_path,), 107)
    assert delays == [2]
    transfer = row(c, "SELECT * FROM mcp_operations WHERE kind='transfer'")
    assert transfer["state"] == "completed" and json.loads(transfer["payload"])["retry_used"]["transfer"] == 1


def test_delivery_recheck_does_not_dispatch(tmp_path):
    from workbench.batch_retry import record_issue_in

    c, make = setup(tmp_path)
    task = make(1, highlights={"variants": []})
    posts = []
    engine(c, posts)
    dispatch_step(c, task, 120)
    c.step(125)
    c.step(130)
    op, = reserve(c, task, 131)
    with c.db.tx() as con:
        con.execute("UPDATE mcp_tasks SET state='partial' WHERE id=?", (task,))
        con.execute("UPDATE mcp_operations SET state='failed' WHERE id=?", (op["id"],))
        record_issue_in(con, op["id"], "DELIVERY_MISSING", ["recheck_delivery"], 132)
    recover_issue(c, action(c, "DELIVERY_MISSING", "recheck_delivery"), 133)
    assert row(c, "SELECT state FROM mcp_tasks WHERE id=?", task)[0] == "verifying"
    assert reserve(c, task, 134)[0]["state"] == "verifying"
    c.step(135)
    assert len(posts) == 1


def test_web_combo_and_original_reconciliation(tmp_path):
    from fastapi.testclient import TestClient
    from workbench.web import create
    from workbench.tests.test_control import fixture, ok

    def client(c):
        return TestClient(create(c, tmp_path / "output", 8100), base_url="http://127.0.0.1:8100",
                          headers={"x-workbench": "1"})

    c, make = setup(tmp_path)
    task, posts, _, replies = lost(c, make, 1)
    for now in (130, 132, 137, 152):
        recovery_step(c, now)
    op = reserve(c, task, 160)[0]
    native = replies["/jobs/job1"]
    path = f"/api/{op['desk_task']}/reconcile/{op['attempt_id']}?batch=job1"
    with client(c) as api:
        assert api.post(f"/api/{op['desk_task']}/redo/a/1?paid=true").status_code == 422
        created, bundle = native["created_at"], native["bundle_hash"]
        native["created_at"] = "2000-01-01T00:00:00Z"
        assert api.post(path).status_code == 422
        native.update(created_at=created, bundle_hash="wrong")
        assert api.post(path).status_code == 422
        native["bundle_hash"] = bundle
        assert api.post(path).json() == ["job1"]
    recovery_step(c, 170)
    assert not row(c, "SELECT id FROM mcp_issues WHERE state='open'")
    assert len(posts) == 1 and reserve(c, task, 175)[0]["state"] == "verifying"
    desk, key = fixture(tmp_path / "web", ok)
    aid = desk.db.view(key)["latest"][0]["id"]
    assert desk.db.claim(aid)
    desk.db.recover()
    with client(desk) as api:
        assert api.post(f"/api/{key}/reconcile/{aid}?batch=a").json() == ["a"]



def settings_client(c, tmp_path, monkeypatch, status):
    from fastapi.testclient import TestClient
    from workbench import credentials
    from workbench.web import create

    async def provider(self, url, **kwargs):
        if status is None:
            raise httpx.ReadTimeout("offline")
        return httpx.Response(status, json={"data": []})

    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-old")
    monkeypatch.setattr(httpx.AsyncClient, "get", provider)
    monkeypatch.setattr(credentials, "_dpapi", lambda data, **kw: data)
    c.switchable = True
    app = create(c, tmp_path / "output", 8100, api_key=credentials.ApiKey(tmp_path))
    return TestClient(app, base_url="http://127.0.0.1:8100", headers={"x-workbench": "1"})


@pytest.mark.parametrize("status,blocked", [(None, False), (503, False), (401, True)])
def test_only_account_rejection_blocks_submission(tmp_path, monkeypatch, status, blocked):
    c, _ = setup(tmp_path)
    with settings_client(c, tmp_path, monkeypatch, status) as api:
        assert api.post("/api/api-key/test", json={"source": "environment"}).status_code == 422
    assert c.account_blocked is blocked


def test_native_account_failure_blocks_next_submission_across_restart(tmp_path, monkeypatch):
    from workbench.control import Coordinator

    c, make = setup(tmp_path)
    task = make(2, highlights={"variants": []})
    posts = []
    replies = engine(c, posts)
    dispatch_step(c, task, 120)
    c.step(125)
    reply = replies["/jobs/job1"]
    reply.update(status="processing_failed", reason="Provider HTTP 401", artifacts=[])
    c.step(130)
    assert c.account_blocked and len(posts) == 1
    c = Coordinator(Ledger(c.db.root), c.clients, c.bindings, c.admit)
    assert c.account_blocked
    recovery_step(c, 131)
    c.step(150)
    assert len(posts) == 1
    with settings_client(c, tmp_path, monkeypatch, 401) as api:
        assert api.post("/api/api-key/test", json={"source": "environment"}).status_code == 422
        assert api.post("/api/device", json={"device": "cpu"}).status_code == 422
        assert not api.app.state.begin_shutdown()
        change = api.post("/api/api-key", json={"source": "custom", "key": "test-new"})
        assert change.json() == {"switching": "gpu"}
        assert api.app.state.begin_shutdown()
    c = Coordinator(Ledger(c.db.root), c.clients, c.bindings, c.admit)
    with settings_client(c, tmp_path, monkeypatch, 200) as api:
        assert c.account_blocked and api.get("/api/services").json()["account_blocked"]
        assert api.post("/api/api-key/test", json={"source": "custom"}).json() == {"ok": True}
        assert not c.account_blocked
    recovery_step(c, 160)
    c.step(170)
    assert len(posts) == len(set(posts)) == 2


@pytest.mark.parametrize("state", ["active", "paused", "sending", "unknown", "isolated", "blocked"])
def test_key_recovery_refuses_unrelated_occupancy(tmp_path, monkeypatch, state):
    c, make = setup(tmp_path)
    task = make(2, highlights={"variants": []})
    dispatch_step(c, task, 120)
    with settings_client(c, tmp_path, monkeypatch, 401) as api:
        api.post("/api/api-key/test", json={"source": "environment"})
        c.step(130)
        other = reserve(c, task, 131)[1]
        c.db.update(other["attempt_id"], state, why="unrelated",
                    batch="other" if state in ("active", "paused") else None)
        assert api.post("/api/api-key", json={"source": "custom", "key": "test-new"}).status_code == 422
        assert not c.next_device and not api.app.state.begin_shutdown()


def test_no_extra_checks_when_retry_policy_zero(tmp_path):
    c, make = setup(tmp_path)
    task, posts, checks, _ = lost(c, make, None)
    with c.db.tx() as con:
        con.execute("""UPDATE mcp_operations SET payload=json_set(payload,'$.retry_policy.reconcile_retries',0)
            WHERE kind='mix'""")
    recovery_step(c, 130)
    assert not recovery_step(c, 160)
    assert len(checks) == len(posts) == 1
    assert row(c, "SELECT state FROM mcp_tasks WHERE id=?", task)[0] == "blocked"



def test_missing_known_job_poll_is_bounded(tmp_path):
    c, make = setup(tmp_path)
    task = make(1, highlights={"variants": []})
    posts = []
    engine(c, posts)
    dispatch_step(c, task, 120)
    c.step(125)
    send = c.clients["a"].send
    lookups = []

    def missing(req, **kwargs):
        if req.url.path == "/jobs/job1":
            lookups.append(req.url.path)
            return httpx.Response(404, request=req)
        return send(req, **kwargs)

    c.clients["a"].send = missing
    for now in (130, 132, 137, 152, 180, 200):
        c.step(now)
        recovery_step(c, now)
    assert len(posts) == 1 and len(lookups) == 5
    assert row(c, "SELECT state FROM mcp_tasks WHERE id=?", task)[0] == "blocked"
    assert row(c, "SELECT state FROM attempts")[0] == "isolated"
