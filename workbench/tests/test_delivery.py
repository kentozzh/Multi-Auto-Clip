import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest

from workbench.delivery import deliver, export
from workbench.intake import Gate, checksum
from workbench.output import install_a, install_b, output_root, reserve, published

from .test_control import fixture, ok


def test_engine_publication_before_any_preview_or_report(tmp_path):
    from auto_clip.jobs.store import JobStore
    from clipper.store import Store, EpisodeJob, published_file

    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30 * i)
    store = JobStore(tmp_path / "auto/data")
    install_a(store, tmp_path)
    episodes = [SimpleNamespace(episode_index=i, episode_id=str(i)) for i in (1, 2)]
    job = SimpleNamespace(job_id="x", batch_id="a", bundle=SimpleNamespace(episodes=episodes))
    path = store._export_path(None, job, ["1", "2"])
    path.write_bytes(b"mixed")
    job.manifest = {"files": [{"name": "clip.mp4", "path": str(path)}]}
    assert store._export_path(None, job, None, allocate=False) == path
    assert store._video_url("x", str(path))
    assert path == tmp_path / "output/剧/混剪/剧第1-2集.mp4"
    web = SimpleNamespace(Store=Store)
    install_b(web, tmp_path)
    store = web.Store(tmp_path / "highlight/jobs")
    job = EpisodeJob("z", "b", 1, tmp_path / "input", tmp_path, frozenset(["highlight", "prefixed"]),
                     highlight_count=1, names=("ep1.mp4", "ep2.mp4"), folder="original")
    for variant, name in (("highlight", "高光"), ("prefixed", "高光接原片")):
        temp = tmp_path / "temp.mp4"
        temp.write_bytes(variant.encode())
        path = store.deliver(job, temp, dict(first_episode=1, last_episode=2), 1, variant, False)
        assert path.parent == tmp_path / "output/剧" / name and not temp.exists()
        assert store._published_output_path("b", "z", published_file(path), job.folder) == path
    assert len(list(tmp_path.rglob("*.mp4"))) == 3
    assert not list(tmp_path.rglob("成片"))
    assert not list(tmp_path.rglob("report-*.json"))


def publish(c, key, data=b"video"):
    """Exercise the actual native manifest readers with isolated engine databases."""
    home = c.db.root
    for a in c.db.view(key)["latest"]:
        side = a["side"]
        folder = home / ("auto/data" if side == "a" else "highlight/jobs")
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(folder / "jobs.sqlite3")) as db, db:
            db.executescript("""
                CREATE TABLE jobs(job_id, batch_id, status, manifest_json);
                CREATE TABLE checkpoints(job_id, stage, payload);
                CREATE TABLE episodes(id, batch_id);
                INSERT INTO episodes VALUES('z','b');
            """)
            for item in a["live"]["items"]:
                job, variant = item["job"], item["variant"]
                rank = 0 if side == "a" else int(item["label"])
                dest = reserve(home, side, a["batch"], job, variant, rank, lambda title: job + ".mp4")
                dest.write_bytes(data)
                info = dict(path=str(dest), size_bytes=len(data), sha256=checksum(dest))
                if side == "a":
                    manifest = dict(files=[dict(info, name="clip.mp4")], used_episode_ids=["ep-1"])
                    db.execute("INSERT INTO jobs VALUES(?,?,?,?)", (job, a["batch"], "succeeded", json.dumps(manifest)))
                else:
                    db.execute("INSERT INTO checkpoints VALUES(?,?,?)",
                               (job, f"export/{rank}/{variant}", json.dumps(dict(info, state="ready"))))
    return output_root(home)


def test_preview_never_copies_or_repairs_an_output(tmp_path):
    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30 * i)
    root = publish(c, key)
    row = c.db.view(key)
    a = row["latest"][0]
    item = a["live"]["items"][0]
    p = deliver(c.db, root, row, a, item)
    assert p == root / "剧/混剪/x.mp4" and item["used"] == ["ep-1"]
    assert published(tmp_path, "a", "x", tmp_path / "old/x.mp4") == p
    with pytest.raises(Gate):
        deliver(c.db, tmp_path / "exports", row, a, item)
    with pytest.raises(Gate):
        deliver(c.db, root, row, a, dict(item, path="/other"))
    p.write_bytes(b"corrupt")
    with pytest.raises(Gate):
        deliver(c.db, root, row, a, item)
    assert list(p.parent.iterdir()) == [p] and p.read_bytes() == b"corrupt"


def test_missing_output_is_not_a_new_render_failure(tmp_path):
    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30 * i)
    for a in c.db.view(key)["latest"]:
        c.db.update(a["id"], "done", live=dict(a["live"], ready=0, errors=1, partial=True))
    assert c.db.view(key)["status"] == "成片缺失"
    assert c.db.summaries()[0]["status"] == "成片缺失"


def test_highlight_report(tmp_path, monkeypatch):
    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30 * i)
    monkeypatch.setattr("workbench.intake.probe", lambda *_: 9.125)
    attempt = c.db.view(key)["latest"][1]["id"]
    folder = publish(c, key)
    for _ in range(2):
        receipt = export(c, folder, key, attempt=attempt)
        files = json.loads((folder / receipt["report"]).read_text(encoding="utf8"))[
            "files"
        ]
        assert len(files) == 2
        assert all(
            x["duration_ms"] == 9125 and x["delivery_mode"] == x["variant"]
            for x in files
        )
    assert len(list(folder.rglob("*.mp4"))) == 3
    assert {f["file"] for f in files} == {"高光/z.mp4", "高光接原片/z.mp4"}
    assert (folder / receipt["report"]).parent == folder / "剧"
    moved = folder / "剧/高光/z.mp4"
    moved.rename(moved.with_suffix(".preserved"))
    assert export(c, folder, key, attempt=attempt)["files"] == 1
    assert not moved.exists()


def test_same_title_attempts_and_remakes_keep_distinct_files(tmp_path):
    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30 * i)
    root = publish(c, key)
    child = c.db.add(dict(c.db.view(key)["plan"], title="单条重做", focus={"parent":key}))
    with c.db.tx() as con:
        con.execute("INSERT INTO attempts(task,side,binding,batch) VALUES(?, 'a', 'a', 'redo')", (child,))
    def path():
        return reserve(tmp_path, "a", "redo", "repeat", "enhanced", 0, lambda title: "x.mp4")
    new = path()
    new.write_bytes(b"second")
    assert path() == new and new.parent == root / "剧/混剪"
    assert (new.parent / "x.mp4").read_bytes() == b"video"
    assert new.read_bytes() == b"second"


def test_legacy_receipt_cannot_resurrect_old_video(tmp_path):
    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30 * i)
    row = c.db.view(key)
    attempt = row["latest"][0]
    item = dict(attempt["live"]["items"][0], archived_only=True)
    old = tmp_path / "exports" / "剧" / key / "增强剧情剪辑" / "1" / "旧成片.mp4"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old video")
    with c.db.tx() as con:
        con.execute("INSERT INTO files VALUES(?,?,?,?,?)",
                    (attempt["id"], item["path"], old.name, old.stat().st_size, checksum(old)))
    with pytest.raises(Gate):
        deliver(c.db, tmp_path / "output", row, attempt, item)
    assert not (tmp_path / "output").exists()


def test_full_export_layout_and_report(tmp_path, monkeypatch):
    from workbench.audit import check_report
    from workbench.review import playlist

    c, key = fixture(tmp_path, ok)
    for i in range(4):
        c.step(100 + 30 * i)
    monkeypatch.setattr("workbench.intake.probe", lambda *_: 5)
    root = publish(c, key)
    for _ in range(2):
        result = export(c, root, key)
        report = root / result["report"]
        assert str(report) == result["report_path"]
        assert report.parent == root / "剧"
        data = json.loads(report.read_text(encoding="utf8"))
        check_report(data)
        assert len(playlist(report.parent, data["files"])) == 3
    assert {p.relative_to(root).as_posix() for p in root.rglob("*.mp4")} == {
        "剧/混剪/x.mp4", "剧/高光/z.mp4", "剧/高光接原片/z.mp4"
    }


def test_native_missing_verified_copy_still_deliverable(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from workbench.web import create

    gone = False

    def route(req):
        if gone and req.url.path == "/batches/b":
            raw = ok(req).json()
            raw["state"] = "partial"
            raw["highlights"][0]["outputs"]["prefixed"] = {
                "state": "failed",
                "error": "missing",
            }
            return httpx.Response(200, json=raw)
        return ok(req)

    c, key = fixture(tmp_path, route)
    for i in range(4):
        c.step(i * 30 + 10)
    monkeypatch.setattr("workbench.intake.probe", lambda *_: 9.125)
    root = publish(c, key, b"original")
    aid = c.db.view(key)["latest"][1]["id"]
    assert export(c, root, key, attempt=aid)["files"] == 2
    gone = True
    with TestClient(
        create(c, root, 8100),
        base_url="http://127.0.0.1:8100",
        headers={"x-workbench": "1"},
    ) as client:
        row = client.post(f"/api/{key}/refresh").json()
        assert row["status"] == "部分交付"
        assert row["latest"][1]["live"]["archived_only"] == 1
        assert client.get(f"/api/{key}/file/{aid}/1").content == b"original"
        assert export(c, root, key, attempt=aid)["files"] == 2
        assert len(c.db.view(key)["attempts"]) == 2
