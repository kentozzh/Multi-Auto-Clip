import json
import os

import pytest
from openpyxl import Workbook

from workbench import batch_import as imp, intake
from workbench.batch_commands import accept
from workbench.batch_plan import preview
from workbench.ledger import Ledger
from workbench.manifest import scan
from workbench.sheet_source import parse_sheet
from workbench.tests.test_batch_plan import source
from workbench.tests.test_batch_sheet import ADDRESS, HEADERS


VIDEO = b"0000ftyp0000"


def one(c, manifest, request="one", retries=3):
    return accept(c, "import_series", dict(
        manifest_id=manifest["manifest_id"], series_id=manifest["summary"]["groups"][0]["series_id"],
        request_id=request, retry_policy={"transfer_retries": retries}), 101)["task_id"]


def sheet(tmp_path):
    c, _ = source(tmp_path, [])
    path = tmp_path / "input.xlsx"
    book = Workbook()
    book.active.append(HEADERS)
    book.active.append(("show", 8, ADDRESS))
    book.save(path)
    return c, path, parse_sheet(c.db, path, (tmp_path,), 100)


def drain(c, task, roots):
    for now in range(105, 115):
        if not imp.import_step(c, task, roots, now):
            with c.db.tx(False) as con:
                return con.execute("SELECT * FROM mcp_tasks WHERE id=?", (task,)).fetchone()
    pytest.fail("import did not settle")


@pytest.mark.parametrize("boundary", ["before", "after", "sealed"])
def test_restart_after_receive(tmp_path, monkeypatch, boundary):
    c, path, manifest = sheet(tmp_path)
    task = one(c, manifest)
    calls = []
    monkeypatch.setattr(intake, "probe", lambda *_: 2)
    monkeypatch.setattr(imp, "sleep", lambda _: None, raising=False)

    def stream(*args, **kwargs):
        calls.append(args[0])
        if boundary == "before" and len(calls) == 1:
            raise SystemExit
        yield VIDEO

    monkeypatch.setattr(imp, "remote", stream, raising=False)
    original = intake.receive
    seal = c.db.seal

    def interrupt_receive(*args, **kwargs):
        result = original(*args, **kwargs)
        if boundary == "after" and len(calls) == 1:
            raise SystemExit
        return result

    def interrupt_seal(*args, **kwargs):
        seal(*args, **kwargs)
        raise SystemExit

    monkeypatch.setattr(intake, "receive", interrupt_receive)
    monkeypatch.setattr(c.db, "seal", interrupt_seal)
    with pytest.raises(SystemExit):
        drain(c, task, (tmp_path,))
    if boundary == "sealed":
        path.unlink()
    c.db = Ledger(tmp_path / "ledger")
    row = drain(c, task, (tmp_path,))
    assert row["state"] == "ready" and row["fingerprint"]
    key, = c.db.keys()
    assert imp.verify_receipt(c.db, key, 8)
    assert calls == [ADDRESS] * (1 if boundary == "sealed" else 2)
    assert len(list((c.db.sources / key).glob("*.orphan"))) == int(boundary == "after")
    assert not c.db.view(key)["attempts"]


@pytest.mark.parametrize("problem", ["replaced", "outside", "duplicate", "bad", "total", "file", "tamper"])
def test_reject(tmp_path, problem, monkeypatch):
    c, _ = source(tmp_path, [("show", 5, 6)])
    root = tmp_path / "input"
    path = root / "show" / "ep5.mp4"
    path.write_bytes(VIDEO)
    path.with_name("ep6.mp4").write_bytes(VIDEO if problem == "duplicate" else VIDEO + b"1")
    task = one(c, scan(c.db, root, (root,), 100))
    if problem != "bad":
        monkeypatch.setattr(intake, "probe", lambda *_: 3)
    if problem == "replaced":
        ts = path.stat().st_mtime_ns
        path.rename(path.with_suffix(".old"))
        path.write_bytes(VIDEO)
        os.utime(path, ns=(ts, ts))
    if problem == "total":
        monkeypatch.setattr(intake, "MAX_TOTAL", len(VIDEO)*2)
    if problem == "file":
        monkeypatch.setattr(intake, "MAX_FILE", len(VIDEO)-1)
    if problem == "tamper":
        assert imp.import_step(c, task, (root,), 104)
        key, = c.db.keys()
        saved = c.db.sources / key / "5.media"
        saved.chmod(0o666)
        saved.write_bytes(VIDEO[:-1] + b"2")
        assert not imp.verify_receipt(c.db, key, 5)
        c.db = Ledger(tmp_path / "ledger")
    assert drain(c, task, () if problem == "outside" else (root,))["state"] == "failed"
    key, = c.db.keys()
    assert not c.db.view(key)["sealed"]
    if problem == "tamper":
        assert not (c.db.sources / key / "6.media").exists()
    with c.db.tx(False) as con:
        issue, = con.execute("SELECT code FROM mcp_issues")
    assert issue[0] == ("SOURCE_CHANGED" if problem in ("replaced", "outside", "tamper") else "INVALID_SOURCE")


def test_shared_budget(tmp_path, monkeypatch):
    from workbench.batch_report import summarize
    from workbench.batch_view import query

    c, path, manifest = sheet(tmp_path)
    delays = []
    calls = []

    def stream(*args, **kwargs):
        calls.append(1)
        yield VIDEO
        raise imp.TransferError("SERVICE_UNAVAILABLE", retryable=True)

    monkeypatch.setattr(imp, "sleep", delays.append)
    monkeypatch.setattr(imp, "remote", stream)
    for request, retries in [("one", 1), ("two", 3)]:
        task = one(c, manifest, request, retries)
        row = drain(c, task, (tmp_path,))
        assert row["state"] == "failed"
        issue, = query(c.db, "list_issues", dict(batch_id=row["batch_id"]))["items"]
        assert issue["stage"] == "transfer" and issue["episode_index"] == 8
        assert issue["used"]["transfer"] == 1 and issue["remaining"]["transfer"] == 0
        assert issue["exhausted"] and not issue["actions"]
        problem, = summarize(c.db, dict(batch_id=row["batch_id"]), 116)["issues"]
        assert problem["exhausted"] and problem["episode_index"] == 8
    assert calls == [1, 1] and delays == [2]
    path.write_bytes(b"changed")
    assert drain(c, one(c, manifest, "changed"), (tmp_path,))["state"] == "failed"
    with c.db.tx(False) as con:
        assert [r[0] for r in con.execute("SELECT code FROM mcp_issues ORDER BY rowid")] == [
            "RETRY_EXHAUSTED", "RETRY_EXHAUSTED", "SOURCE_CHANGED"]


@pytest.mark.parametrize("failure", ["duplicate", "invalid", "tampered"])
def test_failed_receipts_released_after_publication(tmp_path, failure):
    from workbench.batch_claims import release_holds
    from workbench.batch_report import publish_report
    from workbench.library import Library
    from workbench.retention import Retention

    c, _ = source(tmp_path, [("show", 5, 6)])
    c.library = Library(c.db, lambda *_: 3, "test")
    root = tmp_path / "input"
    first = root / "show/ep5.mp4"
    first.write_bytes(VIDEO)
    last = first.with_name("ep6.mp4")
    last.write_bytes(VIDEO if failure == "duplicate" else b"invalid!")
    manifest = scan(c.db, root, (root,), 100)
    task = one(c, manifest)
    row = drain(c, task, (root,))
    assert row["state"] == "failed"
    key, = c.db.keys()
    private = c.db.sources / key / "5.media"
    master, = c.library.pool.iterdir()
    if failure == "duplicate":
        other = one(c, manifest, "shared")
        assert imp.import_step(c, other, (root,), 110)
        shared, = [k for k in c.db.keys() if k != key]
    if failure == "tampered":
        private.chmod(0o666)
        private.write_bytes(VIDEO[:-1] + b"x")
    release_holds(c.db, task, 111)
    Retention(c.library).drain()
    assert private.is_file()
    publish_report(c.db, row["batch_id"], 112)
    release_holds(c.db, task, 113)
    db = Ledger(c.db.root)
    cleanup = Retention(Library(db, lambda *_: 3, "test"))
    with db.tx() as con:
        cleanup.schedule(con)
    cleanup.drain()
    assert first.read_bytes() == VIDEO
    assert not db.view(key)["sealed"]
    if failure == "tampered":
        assert private.is_file() and master.is_file()
        return
    assert not (db.sources / key).exists()
    with db.tx(False) as con:
        assert not con.execute("SELECT 1 FROM master_refs WHERE task=?", (key,)).fetchone()
        assert con.execute("SELECT state FROM mcp_tasks WHERE id=?", (task,)).fetchone()[0] == "failed"
    if failure == "duplicate":
        assert imp.verify_receipt(db, shared, 5) and master.is_file()
    else:
        assert not master.exists()


def test_ranges_and_independent_transfer(tmp_path, monkeypatch):
    c, _ = source(tmp_path, [("show", 5, 7)])
    monkeypatch.setattr(intake, "probe", lambda *_: 2)
    root = tmp_path / "input"
    for i, path in enumerate(root.rglob("*.mp4")):
        path.write_bytes(VIDEO + bytes([i]))
    manifest = scan(c.db, root, (root,), 100)
    for request in ["first", "again"]:
        plan = preview(c, dict(manifest_id=manifest["manifest_id"], retry_policy={"transfer_retries": 0},
                               defaults={"mix": {"range": {"first": 5, "last": 6}}}), 101)
        batch = accept(c, "start_batch", dict(plan_id=plan["plan_id"], request_id=request), 102)
        with c.db.tx(False) as con:
            task = con.execute("SELECT id FROM mcp_tasks WHERE batch_id=?", (batch["batch_id"],)).fetchone()[0]
        row = drain(c, task, (root,))
        assert row["state"] == "queued" and row["fingerprint"]
        with c.db.tx(False) as con:
            link, = con.execute("SELECT * FROM mcp_links WHERE task_id=?", (task,))
        key = link["desk_task"]
        assert json.loads(link["payload"]) == dict(master_id=key, first=5, last=7, ranges={
            "mix": {"first": 5, "last": 6}, "highlights": {"first": 5, "last": 7}})
        assert len([e for e in c.db.events(key) if e["type"] == "received"]) == 3


def test_subscription_survives_restart(tmp_path, monkeypatch):
    c, path, manifest = sheet(tmp_path)
    calls = []
    monkeypatch.setattr(intake, "probe", lambda *_: 2)
    monkeypatch.setattr(imp, "sleep", lambda _: None)

    def stream(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise SystemExit
        yield VIDEO

    monkeypatch.setattr(imp, "remote", stream)
    producer = one(c, manifest, "owner", 1)
    with pytest.raises(SystemExit):
        imp.import_step(c, producer, (tmp_path,), 102)
    c.db = Ledger(tmp_path / "ledger")
    subscriber = one(c, manifest, "subscriber", 0)
    assert drain(c, subscriber, (tmp_path,))["state"] == "importing"
    assert drain(c, producer, (tmp_path,))["state"] == "ready"
    assert drain(c, subscriber, (tmp_path,))["state"] == "ready"
    assert calls == [1, 1]


def test_web_cannot_override_receipts(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from workbench.web import create

    c, path, manifest = sheet(tmp_path)
    task = one(c, manifest)
    monkeypatch.setattr(intake, "probe", lambda *_: 2)
    monkeypatch.setattr(imp, "remote", lambda *a, **kw: (v for v in [VIDEO]))
    assert imp.import_step(c, task, (tmp_path,), 102)
    key, = c.db.keys()
    with TestClient(create(c, tmp_path / "output", 8100), base_url="http://127.0.0.1:8100",
                    headers={"x-workbench": "1"}) as api:
        assert api.post(f"/api/{key}/cancel").status_code == 422
        assert api.post(f"/api/{key}/seal").status_code == 422
        assert api.put(f"/api/{key}/episode/8", content=VIDEO).status_code == 422
    assert drain(c, task, (tmp_path,))["state"] == "ready"
