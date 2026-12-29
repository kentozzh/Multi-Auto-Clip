"""Portable launch and read-only history after a deployment moves."""

import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import portable_env
from workbench import portable
from workbench.delivery import deliver, export
from workbench.intake import Gate
from workbench.ledger import Ledger
from workbench.output import published

from .test_control import fixture, ok
from .test_delivery import publish


def _env(root, prior):
    host = root / "runtime/host13"
    (host / "runtime/desk-v1").mkdir(parents=True)
    for folder, base, exe in (("runtime/python-a", "python311", "python3.exe"),
                              ("runtime/python-b", "python312", "python.exe"),
                              (".cache/hive-ocr", "python311", "python.exe"),
                              ("../mcp-venv", "python311", "python.exe")):
        env = (host / folder).resolve()
        (env / "Scripts").mkdir(parents=True)
        (env / "Scripts" / exe).touch()
        target = host / "runtime" / base
        target.mkdir(exist_ok=True)
        (target / "python.exe").touch()
        old = prior / "runtime/host13/runtime" / base
        (env / "pyvenv.cfg").write_text(
            f"home = {old}\nexecutable = {old / 'python.exe'}\ncommand = {old / 'python.exe'} -m venv {prior / 'runtime/env'}\n"
            "include-system-site-packages = false\n", "utf8")
    return host


def test_repair_is_idempotent_and_rolls_back_all_four(tmp_path, monkeypatch):
    prior = tmp_path / "old"
    root = tmp_path / "新 项目"
    host = _env(root, prior)
    configs = {p: p.read_bytes() for p in root.rglob("pyvenv.cfg")}
    assert len(configs) == 4
    probes = []

    def probe(args, **kwargs):
        probes.append(args[0])
        base = "python312" if args[0].parents[1].name == "python-b" else "python311"
        return SimpleNamespace(returncode=int(len(probes) == 4),
                               stdout=str(host / "runtime" / base).encode("utf8"))

    monkeypatch.setattr(portable_env.subprocess, "run", probe)
    with pytest.raises(RuntimeError):
        portable_env.prepare(host, busy=True)
    assert not probes
    with pytest.raises(RuntimeError):
        portable_env.prepare(host, busy=False)
    assert all(p.read_bytes() == old for p, old in configs.items())
    portable_env.prepare(host, busy=False)
    portable_env.prepare(host, busy=False)
    assert len(probes) == 8
    for p in configs:
        text = p.read_text("utf8")
        assert str(prior) not in text and str(root) in text
        assert "include-system-site-packages = false" in text
    marker = host / "runtime/desk-v1/portable.json"
    assert json.loads(marker.read_text("utf8"))["roots"] == [str(prior), str(root)]


@pytest.mark.parametrize("device", ["desk-v1", "desk-v1-cpu"])
def test_move_preserves_receipts_and_unpreviewed_clips(tmp_path, device, monkeypatch):
    prior, root = tmp_path / "before", tmp_path / "after"
    relative = Path("runtime/host13/runtime") / device
    home = prior / relative
    c, key = fixture(home, ok)
    for i in range(4):
        c.step(100 + 30 * i)
    folder = publish(c, key)
    # The minimal delivery fixture omits the native scheduler state.
    with closing(sqlite3.connect(home / "highlight/jobs/jobs.sqlite3")) as con:
        con.execute("ALTER TABLE episodes ADD COLUMN state TEXT DEFAULT 'completed'")
    row = c.db.view(key)
    a = row["latest"][0]
    deliver(c.db, folder, row, a, a["live"]["items"][0])
    (home / "bindings.json").write_text(json.dumps(c.bindings))
    shutil.copytree(prior, root)
    home = root / relative
    state = dict(roots=[str(prior), str(root)], anchor=str(prior), history=[], bindings=c.bindings)
    (home / "portable.json").write_text(json.dumps(state))
    c.db = Ledger(home)
    original = c.db.view(key)
    adapter = SimpleNamespace(identity=lambda side, anchor: side if anchor == prior / relative else "new")
    bindings, anchor, state = portable.plan(c.db, adapter)
    assert bindings == c.bindings and anchor == prior / relative
    portable.commit(home, bindings, state)
    assert portable.plan(c.db, adapter)[0] == bindings
    monkeypatch.setattr("workbench.intake.probe", lambda *_: 3)
    result = export(c, root / "output", key)
    assert result["files"] == 3 and not result["missing"]
    assert c.db.view(key)["bindings"] == original["bindings"]
    video = Path("output/剧/高光/z.mp4")
    assert published(home, "b", "z", str(prior / video)) == root / video
    (root / video).write_bytes(b"wrong")
    assert export(c, root / "output", key)["missing"] == 1
    assert (prior / video).read_bytes() == b"video"
    with pytest.raises(Gate):
        portable.output_path(home, prior / "output/../outside.mp4")
    with pytest.raises(Gate):
        portable.plan(c.db, SimpleNamespace(identity=lambda *_: "changed"))


def test_different_hardware_inspects_only_terminal_batches(tmp_path):
    prior = tmp_path / "previous"
    home = tmp_path / "runtime/host13/runtime/desk-v1"
    c, key = fixture(home, ok)
    state = dict(roots=[str(prior), str(tmp_path)], anchor=str(prior), history=[], bindings=c.bindings)
    portable.commit(home, c.bindings, state)
    adapter = SimpleNamespace(identity=lambda side, _: "new-" + side)
    with pytest.raises(Gate, match="未结束"):
        portable.plan(c.db, adapter)
    for i in range(4):
        c.step(100 + 30 * i)
    old = c.bindings
    bindings, anchor, state = portable.plan(c.db, adapter)
    assert state["history"] == [old] and anchor == home
    assert json.loads((home / "bindings.json").read_text()) == old
    portable.commit(home, bindings, state)
    c.bindings, c.historical_bindings = bindings, state["history"]
    row = c.db.view(key)
    a = row["latest"][0]
    with pytest.raises(Gate):
        c.client("a", old["a"], submit=True)
    # Read-only refresh is permitted, and still checks the worker and receipt.
    def read_only(side, binding, submit=False):
        assert not submit and binding == bindings[side]
        return c.clients[side]
    c.client = read_only
    assert c.inspect(row, a, a["batch"])[0] == "done"
    assert c.db.view(key)["bindings"] == old
    assert portable.plan(c.db, adapter)[0] == bindings


def test_moved_mp4_streams_from_new_root_and_detects_removal(tmp_path):
    from fastapi.testclient import TestClient
    from workbench.web import create

    old = tmp_path / "old"
    new = tmp_path / "new"
    relative = Path("runtime/host13/runtime/desk-v1")
    c, key = fixture(old / relative, ok)
    for i in range(4):
        c.step(100 + 30 * i)
    sample = tmp_path / "sample.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "color=c=blue:s=160x90:d=0.5", "-c:v", "libx264", sample], check=True)
    publish(c, key, sample.read_bytes())
    old.rename(new)
    home = new / relative
    c.db = Ledger(home)
    (home / "portable.json").write_text(json.dumps(dict(roots=[str(old), str(new)])))
    with TestClient(create(c, new / "output", 8100), base_url="http://127.0.0.1:8100",
                    headers={"x-workbench": "1"}) as client:
        aid = c.db.view(key)["latest"][1]["id"]
        url = f"/api/{key}/file/{aid}/0"
        stream = client.get(url, headers={"Range": "bytes=0-63"})
        assert stream.status_code == 206 and stream.content == sample.read_bytes()[:64]
        report = client.post(f"/api/{key}/export").raise_for_status().json()
        assert report["files"] == 3 and Path(report["report_path"]).is_relative_to(new)
        (new / "output/剧/高光/z.mp4").unlink()
        assert client.post(f"/api/{key}/export").json()["missing"] == 1


def test_mcp_reads_moved_report_and_output_without_rewriting_snapshot(tmp_path):
    from workbench.batch_outputs import _read
    from workbench.batch_report import summarize

    old = tmp_path / "original"
    home = tmp_path / "runtime/host13/runtime/desk-v1-cpu"
    db = Ledger(home)
    (home / "portable.json").write_text(json.dumps(dict(roots=[str(old), str(tmp_path)])))
    media = Path("output/series/高光/test.mp4")
    report = Path("output/reports/b/1/report.json")
    item = dict(path=str(old / media))
    saved = json.dumps(dict(paths=[str(old / report)], series=[dict(files=[item])]))
    with db.tx() as con:
        con.execute("INSERT INTO mcp_snapshots VALUES('s','plan','{}',0,NULL,NULL)")
        con.execute("INSERT INTO mcp_batches VALUES('b',NULL,'s','test','completed',1,0,0,?)",
                    (json.dumps(dict(device="cpu")),))
        con.execute("INSERT INTO mcp_tasks VALUES('t','b','s','completed',NULL,1,0,0,'{}')")
        con.execute("INSERT INTO mcp_outputs VALUES('o','t',NULL,'highlight',0,?)", (json.dumps(item),))
        con.execute("INSERT INTO mcp_reports VALUES('b',1,0,?)", (saved,))
    data = summarize(db, dict(batch_id="b"), 0)
    assert data["paths"] == [str(tmp_path / report)]
    assert data["series"][0]["files"][0]["path"] == str(tmp_path / media)
    assert _read(db, dict(batch_id="b"), None, False)[0][0]["path"] == str(tmp_path / media)
    with db.tx(False) as con:
        assert con.execute("SELECT payload FROM mcp_reports").fetchone()[0] == saved
