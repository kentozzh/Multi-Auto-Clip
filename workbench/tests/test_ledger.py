from concurrent.futures import ThreadPoolExecutor

import pytest

from workbench.contracts import options
from workbench.intake import Gate, draft
from workbench.ledger import Ledger


def init(tmp_path):
    db = Ledger(tmp_path)
    doc = draft("剧", 0, ["e0.mp4", "e1.mp4"])
    row = db.add(doc)
    plan = {**doc, "fingerprint": "f"}
    db.seal(row, plan)
    choice = options(plan, True, True, 1, ["highlight"])
    return db, row, choice


def test_race(tmp_path):
    db, key, choice = init(tmp_path)
    with ThreadPoolExecutor(4) as p:
        list(
            p.map(
                lambda _: db.confirm(key, "f", choice, {"a": "a", "b": "b"}), range(5)
            )
        )
        ids = [x["id"] for x in db.view(key)["attempts"]]
        assert len(ids) == 2
        assert sum(p.map(lambda _: db.claim(ids[0]), range(6))) == 1
    with pytest.raises(Gate):
        db.confirm(key, "f", {**choice, "target": 2}, {"a": "a", "b": "b"})
    db.recover()
    assert db.view(key)["attempts"][0]["state"] == "unknown"
    assert not db.claim(ids[0])
    with pytest.raises(Gate):
        db.redo(key, "a", 1, False)
    db.redo(key, "a", 1, True)
    with pytest.raises(Gate):
        db.redo(key, "a", 1, True)
    assert len(db.view(key)["attempts"]) == 3


def test_restart(tmp_path):
    db, key, choice = init(tmp_path)
    db.confirm(key, "f", choice, {"a": "a", "b": "b"})
    a, b = db.view(key)["attempts"]
    assert db.claim(a["id"])
    db.update(a["id"], "active", batch="abc")
    Ledger(tmp_path).recover()
    assert db.view(key)["attempts"][0]["batch"] == "abc"
    assert not db.claim(a["id"])
    assert db.claim(b["id"])
    db.update(b["id"], "rejected", why="HTTP 422")
    db.redo(key, "b", 1, True)
    assert db.view(key)["latest"][0]["batch"] == "abc"
    assert db.view(key)["latest"][1]["attempt"] == 2
    assert len(db.events(key)) >= 6


def test_fingerprint(tmp_path):
    db, key, choice = init(tmp_path)
    with pytest.raises(Gate):
        db.confirm(key, "new", choice, {"a": "a", "b": "b"})
    with pytest.raises(Gate):
        db.seal(key, {})
    assert not db.view(key)["attempts"]
