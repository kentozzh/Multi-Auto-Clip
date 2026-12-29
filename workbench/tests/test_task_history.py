import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from workbench.ledger import Ledger
from workbench.intake import Gate
from workbench.library import Library
from workbench.retention import Retention, cancel_draft
from .test_web import desk, sealed_series


@pytest.mark.parametrize("shared", [False, True])
def test_cancel_only_discards_this_draft(desk, shared):
    api, c = desk
    db = c.db
    if shared:
        c.library = Library(db, lambda *_: 30, "test")
        Retention(c.library)
    key, draft = sealed_series(api)
    folder = db.sources / key
    (folder / ("a" * 32 + ".part")).write_bytes(b"temp")
    (folder / ("b" * 32 + ".orphan")).write_bytes(b"temp")
    if shared:
        other = c.library.reuse(key, 1, 2, "保留")
    assert api.post(f"/api/{key}/cancel").is_success
    assert not folder.exists()
    assert not db.events(key) and key not in db.keys()
    assert api.get(f"/api/task/{key}").status_code == 422
    assert key not in [r["id"] for r in api.get("/api/tasks?page=1").json()["items"]]
    data = dict(a=True, b=False, paid=True, fingerprint=draft["plan"]["fingerprint"])
    assert api.post(f"/api/{key}/confirm", json=data).status_code == 422
    if shared:
        assert len(list(c.library.pool.iterdir())) == 2
        assert (db.sources / other / "1.media").read_bytes() == b"0000ftyp\x01"
        with db.tx(False) as con:
            assert con.execute("SELECT count(*) FROM media_info").fetchone()[0] == 2
        assert api.post(f"/api/{other}/cancel").is_success
        assert not list(c.library.pool.iterdir())
        with db.tx(False) as con:
            for table in ("master_refs", "media_info", "retention"):
                assert not con.execute(f"SELECT 1 FROM {table}").fetchone()


def test_cancel_refuses_incomplete_and_submitted_tasks(desk):
    api, c = desk
    submitted = c.db.keys()[0]
    raw = api.post("/api/new", json={"title": "待补", "names": ["1.mp4"]}).json()["id"]
    for key in (raw, submitted):
        assert api.post(f"/api/{key}/cancel").status_code == 422
        assert (c.db.sources / key).is_dir()
    assert len(c.db.view(submitted)["attempts"]) == 2


def test_cancel_and_confirm_cannot_both_win(desk):
    api, c = desk
    key, draft = sealed_series(api)
    start = Barrier(2)

    def run(action):
        start.wait()
        try:
            action()
        except Gate:
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        cancel = pool.submit(run, lambda: cancel_draft(c.db, None, key))
        confirm = pool.submit(run, lambda: c.db.confirm(
            key, draft["plan"]["fingerprint"], {"sides": ["a"]}, {"a": "a"}))
    assert cancel.result() != confirm.result()
    if confirm.result():
        assert len(c.db.view(key)["attempts"]) == 1
        assert len(list((c.db.sources / key).glob("*.media"))) == 3
    else:
        assert key not in c.db.keys() and not (c.db.sources / key).exists()


def test_cancel_locked_source_retries_without_accepting_confirmation(desk, monkeypatch):
    from workbench import retention
    api, c = desk
    c.library = Library(c.db, lambda *_: 30, "test")
    policy = Retention(c.library)
    key, draft = sealed_series(api)

    def locked(*args):
        raise PermissionError

    with monkeypatch.context() as m:
        m.setattr(retention, "unlink", locked)
        assert api.post(f"/api/{key}/cancel").json()["pending"]
        assert key not in [r["id"] for r in api.get("/api/tasks").json()]
        data = dict(a=True, b=False, paid=True, fingerprint=draft["plan"]["fingerprint"])
        assert api.post(f"/api/{key}/confirm", json=data).status_code == 422
    policy.drain()
    assert key not in c.db.keys() and not (c.db.sources / key).exists()


def test_batch_duration_counts_overlap_once_and_survives_restart(desk):
    api, c = desk
    db = c.db
    key = db.keys()[0]
    assert db.view(key)["timing"] is None
    with db.tx() as con:
        con.execute("UPDATE series SET submitted=100")
        con.execute("UPDATE attempts SET sent=110,finished=150,state='done' WHERE side='a'")
        con.execute("UPDATE attempts SET sent=120,state='active' WHERE side='b'")
    assert db.view(key)["timing"]["elapsed_seconds"] is None
    with db.tx() as con:
        con.execute("UPDATE attempts SET finished=170,state='done' WHERE side='b'")
    expected = dict(started=110, finished=170, queue_seconds=10, elapsed_seconds=60)
    assert api.get("/api/tasks?page=1").json()["items"][0]["timing"] == expected
    assert api.get(f"/api/task/{key}?compact=true").json()["timing"] == expected
    assert Ledger(db.root).view(key)["timing"] == expected
    report = api.post(f"/api/{key}/export").json()
    assert json.loads(Path(report["report_path"]).read_text(encoding="utf8"))["timing"] == expected
    db.redo(key, "a", 1, True)
    assert db.summaries()[0]["timing"]["elapsed_seconds"] is None
    with db.tx() as con:
        con.execute("UPDATE attempts SET sent=180,finished=200,state='done' WHERE attempt=2")
    expected.update(finished=200, elapsed_seconds=90)
    assert db.summaries()[0]["timing"] == db.view(key)["timing"] == expected
