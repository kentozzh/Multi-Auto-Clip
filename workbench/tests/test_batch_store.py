import json
import sqlite3
from uuid import uuid4

import pytest

from workbench import batch_store as store
from workbench.intake import draft
from workbench.ledger import Ledger


def test_reopen_snapshot(tmp_path):
    root = tmp_path / "device"
    db = Ledger(root)
    desk_task = db.add(draft("剧", 0, ["e0.mp4"]))
    with db.tx() as con:
        con.execute(
            "INSERT INTO attempts(task,side,attempt,binding,live) VALUES (?,?,?,?,?)",
            (desk_task, "a", 1, "test", json.dumps({"estimated_cny": "2.13"})),
        )
        index_names = [
            row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND tbl_name IN ('series','events','retention') ORDER BY name"
            )
        ]
        # Reproduce an older control database with no MCP schema.
        con.execute("PRAGMA defer_foreign_keys=ON")
        for kind in ("view", "table"):
            objects = con.execute(
                "SELECT name FROM sqlite_master WHERE type=? AND name GLOB 'mcp_*' ORDER BY rowid DESC",
                (kind,),
            ).fetchall()
            for name, in objects:
                con.execute(f'DROP {kind} "{name}"')
        assert not con.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'mcp_*'").fetchone()

    db = Ledger(root)
    ref = store.save_snapshot(db, "plan", {"series": [1]}, 100)
    with db.tx() as con:
        accepted = store.copy_snapshot(con, ref, "plan", 101)

    rows = [{"position": index} for index in range(41)]
    args = {"state": "ready"}
    first = store.page(rows, args, ref, db=db)
    db = Ledger(root)
    db = Ledger(root)
    assert db.view(desk_task)["attempts"][0]["live"] == {"estimated_cny": "2.13"}
    with db.tx(False) as con:
        assert [row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND tbl_name IN ('series','events','retention') ORDER BY name"
        )] == index_names

    assert store.load_snapshot(db, ref, "plan", 100 + 86399) == {"series": [1]}
    with pytest.raises(store.StoreError, match="^PLAN_EXPIRED$"):
        store.load_snapshot(db, ref, "plan", 100 + 86400)
    assert store.load_snapshot(db, accepted, "plan", 100 + 86400) == {"series": [1]}
    with pytest.raises(store.StoreError, match="^MANIFEST_EXPIRED$"):
        store.load_snapshot(db, accepted, "manifest", 101)

    cursor = first["next_cursor"]
    assert store.cursor_snapshot(cursor) == ref
    second = store.page(rows, {**args, "cursor": cursor}, ref, db=db)
    third = store.page(rows, {**args, "cursor": second["next_cursor"]}, ref, db=db)
    assert [len(result["items"]) for result in (first, second, third)] == [20, 20, 1]
    assert first["items"] + second["items"] + third["items"] == rows
    assert third["next_cursor"] is None

    other = Ledger(tmp_path / "other")
    with pytest.raises(store.StoreError, match="^PLAN_EXPIRED$"):
        store.load_snapshot(other, ref, "plan", 101)
    changed_cursor = ("2" if cursor[0] == "1" else "1") + cursor[1:]
    for candidate, query, snapshot, ledger in (
        (rows, {**args, "cursor": cursor}, ref, other),
        (rows, {**args, "cursor": changed_cursor}, ref, db),
        (rows, {"state": "done", "cursor": cursor}, ref, db),
        (rows, {**args, "cursor": cursor}, accepted, db),
        (rows[::-1], {**args, "cursor": cursor}, ref, db),
    ):
        with pytest.raises(store.StoreError, match="^CURSOR_EXPIRED$"):
            store.page(candidate, query, snapshot, db=ledger)


def test_task_registration_and_link_share_transaction(tmp_path):
    db = Ledger(tmp_path)
    task_id, batch_id = str(uuid4()), str(uuid4())
    ref = store.save_snapshot(db, "plan", {}, 100)
    plan = draft("剧", 0, ["e0.mp4"])
    with db.tx() as con:
        accepted = store.copy_snapshot(con, ref, "plan", 101)
        con.execute(
            "INSERT INTO mcp_batches(id,plan_id,snapshot_id,source,state,created,updated) "
            "VALUES (?,?,?,?,?,?,?)",
            (batch_id, ref, accepted, "directory", "queued", 101, 101),
        )
        con.execute(
            "INSERT INTO mcp_tasks(id,batch_id,series_id,state,created,updated,payload) "
            "VALUES (?,?,?,?,?,?,?)",
            (task_id, batch_id, str(uuid4()), "queued", 101, 101, "{}"),
        )

    with pytest.raises(sqlite3.IntegrityError):
        with db.tx() as con:
            rolled_back = db.add_in(con, plan, now=102)
            store.link_task(con, str(uuid4()), rolled_back, "parent", 102)

    with db.tx() as con:
        assert con.execute("SELECT id FROM series WHERE id=?", (rolled_back,)).fetchone() is None
        desk_task = db.add_in(con, plan, now=102)
        store.link_task(con, task_id, desk_task, "parent", 102)
    with db.tx(False) as con:
        assert con.execute("SELECT desk_task FROM mcp_links WHERE task_id=?",
                           (task_id,)).fetchone()[0] == desk_task
    assert db.events(desk_task)[0]["type"] == "created"


def test_page_requires_database_for_cursors(tmp_path):
    db = Ledger(tmp_path)
    ref = store.save_snapshot(db, "page", {}, 100)
    rows = [{"position": 1}, {"position": 2}]
    assert store.page(rows, {}, ref) == {"items": rows, "next_cursor": None}
    with pytest.raises(TypeError, match="db is required"):
        store.page(rows, {"limit": 1}, ref)
    first = store.page(rows, {"limit": 1}, ref, db=db)
    with pytest.raises(TypeError, match="db is required"):
        store.page(rows, {"limit": 1, "cursor": first["next_cursor"]}, ref)
