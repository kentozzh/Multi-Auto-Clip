import json
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread

import httpx
import pytest

from workbench import batch_runner as runner
from workbench.batch_claims import reserve
from workbench.batch_commands import accept
from workbench.batch_plan import preview
from workbench.batch_view import project
from workbench.ledger import Ledger
from workbench.library import Library
from workbench.manifest import scan
from workbench.retention import Retention
from workbench.tests.test_batch_dispatch import engine
from workbench.tests.test_batch_outputs import films
from workbench.tests.test_batch_plan import source
from workbench.tests.test_batch_recovery import row


def prepared(tmp_path):
    c, _ = source(tmp_path, [("bad", 1, 2), ("ok", 1, 2)])
    c.bindings = dict(a="gpu-a", b="gpu-b")
    c.library = Library(c.db, lambda *_: 12, "test")
    root = tmp_path / "input"
    for path in root.rglob("*.mp4"):
        path.write_bytes(b"0000ftyp" + path.name.encode())
    manifest = scan(c.db, root, (root,), 100)
    return c, root, manifest


def batch(c, manifest):
    defaults = dict(mix=dict(mode="select_n", count=1), highlights=dict(variants=[]))
    plan = preview(c, dict(manifest_id=manifest["manifest_id"], defaults=defaults), 100)
    return accept(c, "start_batch", dict(plan_id=plan["plan_id"], request_id="batch"), 101)["batch_id"]


def test_restart_every_boundary(tmp_path, monkeypatch):
    c, root, manifest = prepared(tmp_path)
    ref = batch(c, manifest)
    (root / "bad/ep1.mp4").write_bytes(b"changed")
    task, = row(c, "SELECT id FROM mcp_tasks WHERE json_extract(payload,'$.title')='ok'")

    def restart():
        c.db = Ledger(c.db.root)
        c.library = Library(c.db, lambda *_: 12, "test")
        c.next.clear()
        runner.restore(c.db)
        maintenance = Retention(c.library)
        with c.db.tx() as con:
            maintenance.schedule(con)
        maintenance.drain()

    restart()
    assert runner.busy(c.db)
    for now in (103, 104, 105):
        assert runner.step(c, (root,), now)
        assert runner.busy(c.db)
    assert row(c, "SELECT fingerprint FROM mcp_tasks WHERE id=?", task)[0]
    assert row(c, "SELECT count(*) FROM mcp_tasks WHERE state='failed'")[0] == 1
    master, = row(c, "SELECT desk_task FROM mcp_links WHERE task_id=?", task)
    media = c.db.sources / master / "1.media"
    with c.db.tx() as con:
        con.execute("DELETE FROM mcp_holds WHERE task_id=?", (task,))
    restart()
    assert row(c, "SELECT 1 FROM mcp_protected WHERE desk_task=?", master)
    claim, = reserve(c, task, 110)
    restart()
    assert runner.step(c, (root,), 120)
    op, = reserve(c, task, 120)
    assert op["id"] == claim["id"] and op["state"] == "queued" and media.exists()
    posts = []
    replies = engine(c, posts)
    send = c.clients["a"].send

    def interrupted(req, **kwargs):
        if req.url.path == "/api/batches":
            return httpx.Response(200, request=req, json=dict(total=1, batches=[dict(batch_id="job1")]))
        response = send(req, **kwargs)
        if req.url.path == "/batches":
            replies["/batches/job1"]["created_at"] = datetime.now(timezone.utc).isoformat()
            raise SystemExit
        return response

    c.clients["a"].send = interrupted
    with pytest.raises(SystemExit):
        c.step(130)
    restart()
    assert reserve(c, task, 131)[0]["state"] == "unknown"
    reply = replies["/batches/job1"]
    reply["status"] = reply["jobs"][0]["status"] = "running"
    assert runner.step(c, (root,), 132)
    op, = reserve(c, task, 133)
    assert op["origin"]["batch"] == "job1"
    assert not row(c, "SELECT 1 FROM mcp_reports WHERE batch_id=?", ref)
    reply["status"] = "succeeded"
    films(c, op, reply["jobs"])
    c.step(150)
    restart()
    assert media.exists() and runner.busy(c.db)
    with monkeypatch.context() as patch:
        def crash(*args):
            raise SystemExit
        patch.setattr(runner, "release_holds", crash)
        with pytest.raises(SystemExit):
            runner.step(c, (root,), 160)
    report = json.loads(row(c, "SELECT payload FROM mcp_reports ORDER BY revision DESC")[0])
    assert report["state"] == "partial" and report["summary"]["selected"] == 1
    assert all(Path(p).is_file() for p in report["paths"])
    assert media.exists()
    restart()
    assert runner.step(c, (root,), 170)
    c.db.retention.drain()
    assert not media.exists()
    assert (root / "ok/ep1.mp4").read_bytes() == b"0000ftypep1.mp4"
    assert not runner.busy(c.db)
    assert not runner.step(c, (root,), 180)
    assert project(c.db, ref, 180)["revision"] == report["revision"]
    c.step(200)
    assert len(posts) == 1 and row(c, "SELECT count(*) FROM attempts")[0] == 1


def test_unresolved_receipt_stays_blocked_without_republishing(tmp_path):
    from workbench.tests.test_batch_claims import setup
    from workbench.tests.test_batch_recovery import lost

    c, make = setup(tmp_path)
    task, posts, checks, _ = lost(c, make, None)
    ref, = row(c, "SELECT batch_id FROM mcp_tasks WHERE id=?", task)
    for now in (135, 137, 142, 157):
        assert runner.step(c, (), now)
    status = project(c.db, ref, 157)
    assert status["state"] == "blocked" and status["settled"]
    assert runner.busy(c.db)
    c.db = Ledger(c.db.root)
    runner.restore(c.db)
    assert not runner.step(c, (), 200)
    assert project(c.db, ref, 200)["revision"] == status["revision"]
    assert row(c, "SELECT 1 FROM mcp_holds WHERE task_id=?", task)
    assert len(posts) == 1 and len(checks) == 4


def test_bad_seal_stops_only_its_series(tmp_path):
    c, root, _ = prepared(tmp_path)
    (root / "bad/ep1.mp4").write_bytes(b"0000ftypdifferent")
    batch(c, scan(c.db, root, (root,), 100))
    for now in (110, 111, 112):
        runner.step(c, (root,), now)
    bad, = row(c, "SELECT id FROM mcp_tasks WHERE json_extract(payload,'$.title')='bad'")
    reserve(c, bad, 113)
    with c.db.tx() as con:
        con.execute("UPDATE mcp_tasks SET fingerprint='invalid' WHERE id=?", (bad,))
    assert runner.step(c, (root,), 114)
    assert row(c, "SELECT state FROM mcp_tasks WHERE id=?", bad)[0] == "failed"
    assert row(c, "SELECT code FROM mcp_issues WHERE task_id=?", bad)[0] == "SOURCE_CHANGED"
    assert row(c, "SELECT count(*) FROM mcp_tasks WHERE state='running'")[0] == 1
    assert row(c, "SELECT count(*) FROM attempts")[0] == 1
    assert not runner.step(c, (root,), 115)
    assert row(c, "SELECT count(*) FROM attempts")[0] == 1


def draft(c, manifest, key="draft", index=0):
    group = manifest["summary"]["groups"][index]
    return accept(c, "import_series", dict(manifest_id=manifest["manifest_id"],
                                           series_id=group["series_id"], request_id=key), 101)


def test_config_and_expiry(tmp_path):
    from workbench.batch_store import save_snapshot

    c, root, manifest = prepared(tmp_path)
    config = tmp_path / "mcp-config.json"
    assert not runner.configured_roots(tmp_path)
    for value in ("{", "[]", "{}", '{"roots": 1}', json.dumps(dict(roots=str(root))),
                  json.dumps(dict(roots=[str(root), "../bad"])), json.dumps(dict(roots=[str(config)])),
                  json.dumps(dict(roots=[str(root / "missing")]))):
        config.write_text(value, encoding="utf-8")
        assert not runner.configured_roots(tmp_path)
    config.write_text(json.dumps(dict(roots=[str(root)])), encoding="utf-8-sig")
    roots = runner.configured_roots(tmp_path)
    assert roots == (root,)
    ref = draft(c, manifest)["batch_id"]
    page = save_snapshot(c.db, "page", {}, 100)
    plan = preview(c, dict(manifest_id=manifest["manifest_id"]), 100)["plan_id"]
    for now in (86500, 86501, 86502):
        assert runner.step(c, roots, now)
    assert project(c.db, ref, 86503)["state"] == "ready"
    assert not row(c, "SELECT id FROM mcp_snapshots WHERE id IN (?,?)", page, plan)
    assert row(c, "SELECT id FROM mcp_snapshots WHERE parent_id=?", manifest["manifest_id"])
    assert row(c, "SELECT id FROM mcp_snapshots WHERE id=?", manifest["manifest_id"])
    assert len(list(root.rglob("*.mp4"))) == 4


def test_idle_switch_and_shutdown(tmp_path):
    from fastapi.testclient import TestClient
    from workbench.web import create

    c, root, manifest = prepared(tmp_path)
    c.switchable = True
    ref = draft(c, manifest)["batch_id"]
    app = create(c, tmp_path / "output", 8100)
    with TestClient(app, base_url="http://127.0.0.1:8100", headers={"x-workbench": "1"}) as api:
        for now in (102, 103, 104):
            assert not app.state.begin_shutdown()
            assert api.post("/api/device", json={"device": "cpu"}).status_code == 422
            assert runner.step(c, (root,), now)
        assert project(c.db, ref, 105)["state"] == "ready"
        assert not runner.busy(c.db)
        assert api.post("/api/device", json={"device": "cpu"}).status_code == 200
        assert app.state.begin_shutdown()
        c.next_device = None
        assert api.post("/api/device", json={"device": "cpu"}).status_code == 409


def test_independent_recovery_during_slow_ingest(tmp_path, monkeypatch):
    from workbench import batch_import
    from workbench.tests.test_batch_claims import setup
    from workbench.tests.test_batch_recovery import lost

    c, make = setup(tmp_path)
    task, posts, checks, _ = lost(c, make, None, matches=1, crash=True)
    c.library = Library(c.db, lambda *_: 12, "test")
    root = tmp_path / "input"
    ref = draft(c, scan(c.db, root, (root,), 100))["task_id"]
    receiving, release, done, stop = Event(), Event(), Event(), Event()
    local, verify = batch_import._local, runner.verify_outputs

    def blocked(*args):
        receiving.set()
        assert release.wait(10)
        return local(*args)

    def verified(*args):
        assert receiving.wait(5)
        result = verify(*args)
        if args[1] == task and result["state"] == "failed":
            done.set()
        return result

    monkeypatch.setattr(batch_import, "_local", blocked)
    monkeypatch.setattr(runner, "verify_outputs", verified)
    worker = Thread(target=runner.serve, args=(c, (root,), stop))
    worker.start()
    try:
        assert receiving.wait(5)
        assert runner.busy(c.db)
        assert done.wait(5)
        assert len(checks) == len(posts) == 1
        assert row(c, "SELECT state FROM mcp_tasks WHERE id=?", ref)[0] == "importing"
    finally:
        stop.set()
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert row(c, "SELECT count(*) FROM mcp_operations WHERE task_id=? AND kind='transfer' "
                  "AND state='completed'", ref)[0] == 1


def test_locked_report_is_retried_in_isolation(tmp_path, monkeypatch, caplog):
    c, root, manifest = prepared(tmp_path)
    first = draft(c, manifest)["batch_id"]
    second = draft(c, manifest, "second", 1)["batch_id"]
    publish = runner.publish_report
    calls = []

    def locked(db, ref, now):
        calls.append(ref)
        if ref == first and now <= 104:
            raise PermissionError("secret")
        return publish(db, ref, now)

    monkeypatch.setattr(runner, "publish_report", locked)
    for now in (102, 103, 104):
        assert runner.step(c, (root,), now)
    assert project(c.db, first, 104)["summary"]["publication_pending"]
    assert project(c.db, second, 104)["settled"]
    assert "PermissionError" in caplog.text and "secret" not in caplog.text
    assert runner.busy(c.db) and runner.step(c, (root,), 105)
    assert not runner.busy(c.db) and not runner.step(c, (root,), 106)
    assert calls == [first, second, first]


def test_launch_orders_recovery_and_joins_threads(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from threading import current_thread
    from types import SimpleNamespace

    from workbench import launch

    c, root, manifest = prepared(tmp_path)
    ref = draft(c, manifest)["batch_id"]
    base = tmp_path / "shared"
    base.mkdir()
    (base / "mcp-config.json").write_text(json.dumps(dict(roots=[str(root)])))
    state = SimpleNamespace(home=lambda _: c.db.root, base=base)
    args = SimpleNamespace(check=False, port=8100, multi=False, name="sandbox", library=False)
    workers = []
    online, ready, done = Event(), Event(), Event()

    def control(stop):
        workers.append(current_thread())
        online.set()
        stop.wait(10)

    def clean(self, stop):
        workers.append(current_thread())
        if getattr(c.db, "_transfers_checked", False):
            ready.set()
        self.wake.wait(10)

    def published(*args):
        data = publish(*args)
        workers.append(current_thread())
        done.set()
        return data

    def ui(*args):
        assert ready.wait(5) and online.wait(5) and done.wait(5)
        assert project(c.db, ref, 120)["state"] == "ready"
        raise RuntimeError("exit test")

    publish = runner.publish_report
    monkeypatch.setattr(launch, "services", lambda *a, **kw: nullcontext(c))
    monkeypatch.setattr(launch, "serve_ui", ui)
    monkeypatch.setattr(c, "serve", control)
    monkeypatch.setattr(Retention, "run", clean)
    monkeypatch.setattr(runner, "publish_report", published)
    with pytest.raises(RuntimeError, match="exit test"):
        launch.run_desk(args, state, "gpu", False, None)
    assert len(workers) == 3 and all(not worker.is_alive() for worker in workers)
    assert c.mcp_roots == (root,)
