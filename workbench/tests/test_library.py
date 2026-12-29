import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from workbench.intake import Gate, draft, publish, receive
from workbench.ledger import Ledger
from workbench.library import Library


def seed(db, library):
    plan = draft("原剧", 0, ["ep0.mp4", "ep1.mp4", "ep2.mp4"])
    key = db.add(plan)
    for i in range(3):
        info = receive(db.sources / key, i, [b"0000ftyp" + bytes([i])], library=library)
        db.record(key, "received", index=i, **info)
    db.seal(key, publish(db.sources / key, plan, library=library))
    return key


def test_reuse_concurrent_reopen_and_invalidate(tmp_path):
    db = Ledger(tmp_path)
    calls = []

    def probe(p, i):
        calls.append(i)
        return 42.0

    lib = Library(db, probe, "edition1")
    key = seed(db, lib)
    assert len(calls) == 3

    def reuse(i):
        return lib.reuse(key, 1, 2, "副本" + str(i))

    with ThreadPoolExecutor(4) as pool:
        tasks = list(pool.map(reuse, range(4)))
    assert len(set(tasks)) == 4 and len(calls) == 3
    for target in tasks:
        r = db.view(target)
        assert r["sealed"] and not r["attempts"] and r["plan"]["bytes"] == 18
        for i in (1, 2):
            assert os.path.samefile(
                db.sources / key / f"{i}.media", db.sources / target / f"{i}.media"
            )
        assert lib.stats(target)["linked_bytes"] == 18
    assert lib.stats(key)["probe_hits"] == 3
    assert lib.stats(tasks[0])["engine_hits"] == 0
    new = Library(Ledger(tmp_path), probe, "edition2")
    new.reuse(key, 1, 2, "新版本")
    assert len(calls) == 5
    with db.tx() as con:
        con.execute("UPDATE media_info SET seconds=77")
    target = new.reuse(key, 1, 2, "索引损坏")
    assert len(calls) == 7 and db.view(target)["plan"]["episodes"][0]["duration"] == 42
    with pytest.raises(Gate):
        new.reuse(key, 0, 4, "超界")
    p = db.sources / key / "1.media"
    p.chmod(0o600)
    p.write_bytes(b"tampered!")
    with pytest.raises(Gate):
        new.reuse(key, 0, 2, "损坏")
    for task in [key, *tasks]:
        assert lib.stats(task)["quarantined"]
    assert not db.view(key)["attempts"]


def test_verified_uploads_share_content_not_order(tmp_path):
    db = Ledger(tmp_path)
    lib = Library(db, lambda p, i: 10.0, "fixed")
    a = seed(db, lib)
    b = seed(db, lib)
    assert lib.stats(a)["linked_bytes"] == 0
    assert lib.stats(b)["linked_bytes"] == 27
    assert os.path.samefile(db.sources / a / "2.media", db.sources / b / "2.media")
    assert lib.stats(b)["public_bytes_saved"] == 0
    with pytest.raises(Gate):
        lib.reuse(a, 2, 1, "错误")


def test_damaged_index_type_and_disk_failure(tmp_path, monkeypatch):
    db = Ledger(tmp_path)
    lib = Library(db, lambda p, i: 1.0, "edition")
    old = seed(db, lib)
    with db.tx() as con:
        con.execute("UPDATE media_info SET seconds='invalid'")
    copy = lib.reuse(old, 1, 2, "重建")
    assert lib.stats(copy)["probe_builds"] == 2

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(OSError):
        lib.reuse(old, 0, 1, "失败")
    failed = db.view(db.keys()[-1])
    assert not failed["sealed"] and not failed["attempts"]
    assert db.view(old)["sealed"]


def test_legacy_first_reuse_tracks_both_links(tmp_path, monkeypatch):
    db = Ledger(tmp_path)
    monkeypatch.setattr("workbench.intake.probe", lambda *_: 10)
    original = seed(db, None)
    lib = Library(db, lambda *_: 10, "edition")
    first = lib.reuse(original, 1, 2, "新任务")
    assert lib.stats(first)["linked_bytes"] == 18
    assert lib.stats(original)["linked_bytes"] == 0
    p = db.sources / first / "1.media"
    p.chmod(0o600)
    p.write_bytes(b"tampered!")
    with pytest.raises(Gate):
        lib.reuse(first, 1, 2, "拒绝")
    assert all(lib.stats(k)["quarantined"] for k in (first, original))


def test_api_reuse_only_previews_and_can_be_disabled(tmp_path):
    from fastapi.testclient import TestClient

    from workbench.web import create

    from .test_control import fixture, ok

    c, _ = fixture(tmp_path, ok)
    c.library = Library(c.db, lambda p, i: 10, "edition")
    key = seed(c.db, c.library)
    body = {"first": 0, "last": 1, "title": "新任务"}
    with TestClient(
        create(c, tmp_path / "out", 8100),
        base_url="http://127.0.0.1:8100",
        headers={"x-workbench": "1"},
    ) as client:
        row = client.post(f"/api/{key}/reuse", json=body).json()
        assert row["sealed"] and row["received"] == [0, 1] and not row["attempts"]
        assert row["library"]["linked_bytes"] == 18
        c.library = None
        assert client.post(f"/api/{key}/reuse", json=body).status_code == 422
        assert client.get("/api/task/" + row["id"]).json()["received"] == [0, 1]
