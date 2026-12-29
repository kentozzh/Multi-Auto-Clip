import json
import os
import sqlite3
import time
from contextlib import closing
from threading import Event, Thread

import pytest

from workbench.intake import Gate, checksum
from workbench.ledger import Ledger
from workbench.library import Library
from workbench.retention import DAY, Retention

from .test_library import seed


def setup(tmp_path):
    db = Ledger(tmp_path)
    lib = Library(db, lambda *_: 12, "test")
    key = seed(db, lib)
    db.confirm(key, db.view(key)["plan"]["fingerprint"], {"sides": ["a", "b"]}, {"a":"a","b":"b"})
    return lib, key


def end(db, key):
    for a in db.view(key)["latest"]:
        db.update(a["id"], "done", batch=a["side"], live={"ready": 1})


@pytest.mark.parametrize("state", ["waiting", "paused", "blocked", "unknown", "isolated", "active"])
def test_waits_for_both_sides_and_preserves_shared_drafts(tmp_path, state):
    lib, key = setup(tmp_path)
    db = lib.db
    policy = Retention(lib)
    child = lib.reuse(key, 1, 2, "副本")
    a, b = db.view(key)["latest"]
    db.update(a["id"], "done", batch="a")
    db.update(b["id"], state, batch="b")
    with db.tx() as con:
        policy.schedule(con)
    policy.drain()
    assert not lib.stats(key)["closed"]
    assert len(list((db.sources/key).glob("*.media"))) == 3
    db.update(b["id"], "rejected")
    policy.drain()
    assert lib.stats(key)["released"] and not (db.sources/key).exists()
    assert len(list(lib.pool.iterdir())) == 2
    for e in db.view(child)["plan"]["episodes"]:
        assert checksum(db.sources/child/f"{e['episode_index']}.media") == e["sha256"]
    with pytest.raises(Gate, match="重新导入"):
        db.redo(key, "a", 1, True)
    with pytest.raises(Gate, match="重新导入"):
        lib.reuse(key, 1, 2, "已清理")
    db.confirm(child, db.view(child)["plan"]["fingerprint"], {"sides":["a"]}, {"a":"a"})
    end(db, child)
    policy.drain()
    assert not list(lib.pool.iterdir()) and not list(db.sources.iterdir())


def test_interrupted_files_only_known_names_older_than_one_day(tmp_path):
    lib, key = setup(tmp_path)
    db = lib.db
    now = time.time()
    draft = db.add({"source":"files"})
    def old(path, age=DAY+1):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"content")
        os.utime(path, (now-age, now-age))
        return path
    active = old(db.sources/key/("a"*32+".part"))
    stale = old(db.sources/draft/("b"*32+".part"))
    orphan = old(db.sources/draft/("c"*32+".orphan"))
    fresh = old(db.sources/draft/("d"*32+".part"), DAY-1)
    unknown = old(db.sources/draft/"manual.part")
    valid = old(db.sources/draft/"1.media")
    stray = old(lib.pool/("f"*64+"-7"))
    orphan_master = old(lib.pool/("e"*64+"-7"))
    linked_orphan = db.sources/draft/("f"*32+".orphan")
    os.link(orphan_master, linked_orphan)
    group = tmp_path/"output/剧/混剪"
    video = old(group/"clip.mp4")
    stage = old(group/(".delivery-"+"1"*32+"-abcdefgh")/"clip.mp4")
    os.utime(stage.parent,(now-DAY-1,now-DAY-1))
    policy = Retention(lib)
    policy.interrupted(now)
    assert not stale.exists() and not orphan.exists()
    assert not any(p.exists() for p in (stray, orphan_master, linked_orphan))
    assert all(p.exists() for p in (active, stage, fresh, unknown, valid, video))
    end(db, key)
    policy.interrupted(now)
    assert not stage.exists() and video.is_file()


def test_restart_retries_incomplete_release_without_erasing_output(tmp_path, monkeypatch):
    lib, key = setup(tmp_path)
    db = lib.db
    end(db, key)
    (tmp_path/"output").mkdir()
    out = tmp_path/"output/film.mp4"
    out.write_bytes(b"video")
    policy = Retention(lib)
    with db.tx() as con:
        policy.schedule(con)
    from workbench import retention
    real = retention.unlink
    def locked(path, *args):
        if path.name == "1.media":
            raise PermissionError
        real(path, *args)
    monkeypatch.setattr(retention, "unlink", locked)
    policy.drain()
    assert not lib.stats(key)["released"]
    monkeypatch.setattr(retention, "unlink", real)
    policy = Retention(Library(Ledger(tmp_path)))
    stop = Event()
    worker = Thread(target=policy.run,args=(stop,))
    worker.start()
    try:
        for _ in range(150):
            if lib.stats(key)["released"]:
                break
            time.sleep(.02)
        assert lib.stats(key)["released"]
    finally:
        stop.set()
        policy.wake.set()
        worker.join(5)
    assert not worker.is_alive() and out.read_bytes() == b"video"
    assert not list(lib.pool.iterdir())
    assert len([e for e in db.events(key) if e["type"]=="sources_released"]) == 1


def test_analysis_expiry_keeps_receipts_and_stats(tmp_path):
    lib, key = setup(tmp_path)
    db = lib.db
    policy = Retention(lib)
    for name in ("auto/data", "highlight/jobs"):
        folder = tmp_path / name
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(folder/"jobs.sqlite3")) as con:
            if name.startswith("auto"):
                con.executescript("""
                    CREATE TABLE jobs(job_id,batch_id,status);
                    INSERT INTO jobs VALUES('x','a','succeeded');
                    CREATE TABLE cache(item_key TEXT PRIMARY KEY, payload);
                    INSERT INTO cache VALUES('ocr','text');
                    CREATE TABLE checkpoints(job_id,stage,item_key,payload);
                    INSERT INTO checkpoints VALUES('x','enhanced','episodes','private'),
                        ('x','enhanced','delivery','{"value":{"sha256":"sum","summary":{"outcome":"base"},"plan":"private"}}'),
                        ('other','enhanced','selection','other');
                """)
            else:
                con.executescript("""
                    CREATE TABLE episodes(id,batch_id,state);
                    INSERT INTO episodes VALUES('y','b','completed');
                    CREATE TABLE checkpoints(job_id,stage,payload);
                    INSERT INTO checkpoints VALUES('y','decision','{"data":{"highlights":[{"title":"private"},{}]}}'),
                        ('y','merge','private'),('y','export/1/highlight','receipt'),('y','result','timings');
                """)
    end(db,key)
    policy.drain()
    now = time.time()
    policy.expire(now)
    policy.expire(now+30*DAY-10)
    assert not lib.stats(key)["analysis_expired"]
    with closing(policy.engine("a")) as con:
        assert con.execute("SELECT count(*) FROM cache").fetchone()[0] == 1
    policy.expire(now+30*DAY+5)
    assert lib.stats(key)["analysis_expired"]
    with closing(policy.engine("a")) as con:
        assert not con.execute("SELECT * FROM cache").fetchall()
        assert con.execute("SELECT payload FROM checkpoints WHERE job_id='other'").fetchone() == ("other",)
        payload, = con.execute("SELECT payload FROM checkpoints WHERE job_id='x'").fetchone()
        assert "private" not in payload and "base" in payload
    with closing(policy.engine("b")) as con:
        items = dict(con.execute("SELECT stage,payload FROM checkpoints"))
        assert set(items) == {"decision","export/1/highlight","result"}
        assert json.loads(items["decision"])["data"]["highlights"] == [{},{}]
    with db.tx(False) as con:
        assert not con.execute("SELECT * FROM media_info").fetchall()
    with closing(policy.engine("a")) as con, con:
        for payload in ("first", "replacement"):
            con.execute("INSERT OR REPLACE INTO cache VALUES('frame',?)", (payload,))
        assert con.execute("SELECT count(*) FROM cache_age").fetchone()[0] == 1
    policy.expire(time.time())
    with closing(policy.engine("a")) as con:
        assert con.execute("SELECT payload FROM cache").fetchone()[0] == "replacement"


def test_active_task_delays_expiration(tmp_path):
    lib, key = setup(tmp_path)
    policy = Retention(lib)
    end(lib.db, key)
    policy.drain()
    next_key = seed(lib.db, lib)
    lib.db.confirm(next_key, lib.db.view(next_key)["plan"]["fingerprint"], {"sides":["a"]}, {"a":"a"})
    assert not policy.expire(time.time() + 31*DAY)
    assert not lib.stats(key)["analysis_expired"]
    assert not lib.stats(next_key)["closed"]
