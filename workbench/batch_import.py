"""Advance one logical series by one durable receipt or its final seal."""

import json
from contextlib import closing
from pathlib import Path
from time import sleep
from typing import TYPE_CHECKING
from uuid import uuid4

from . import intake
from .batch_retry import claim_transfer_attempt, record_issue_in, transfer_operation
from .batch_store import StoreError, bump, link_task, load_snapshot
from .manifest import check_file, open_file
from .sheet_source import resolve_link
from .transfer import Transfer, TransferError, remote

if TYPE_CHECKING:
    from .control import Coordinator
    from .ledger import Ledger


def _receipts(db, key):
    return {e["details"]["index"]: e["details"] for e in db.events(key)
            if e["type"] == "received"}


def verify_receipt(db: "Ledger", key: str, index: int) -> bool:
    receipt = _receipts(db, key).get(index)
    if not receipt:
        return False
    path = db.sources / key / f"{index}.media"
    try:
        return (path.is_file() and not path.is_symlink()
                and path.stat().st_size == receipt["size"]
                and intake.checksum(path) == receipt["sha256"])
    except OSError:
        return False


def _transition(con, row, state, now, fingerprint=None, error=None):
    if error:
        record_issue_in(con, row.get("transfer", row["op"]), error, [], now)
    con.execute("UPDATE mcp_operations SET state=?,updated=?,revision=revision+1 WHERE id=?",
                ("completed" if fingerprint else state, now, row["op"]))
    con.execute("UPDATE mcp_tasks SET state=?,fingerprint=?,updated=?,revision=revision+1 WHERE id=?",
                (state, fingerprint, now, row["id"]))
    if row["import_only"]:
        con.execute("UPDATE mcp_batches SET state=? WHERE id=?", (state, row["batch_id"]))
    bump(con, row["batch_id"], now)


def _bind(db, task_id, now):
    with db.tx() as con:
        row = con.execute(
            """SELECT t.*,o.id AS op,b.plan_id,b.snapshot_id,b.source,b.payload AS batch,
                      l.desk_task AS master
               FROM mcp_tasks t JOIN mcp_batches b ON b.id=t.batch_id
               JOIN mcp_operations o ON o.task_id=t.id AND o.kind='import'
               LEFT JOIN mcp_links l ON l.task_id=t.id AND l.kind='master'
               WHERE t.id=? AND t.state IN ('queued','importing') AND t.fingerprint IS NULL
               AND o.state IN ('queued','importing')""", (task_id,),
        ).fetchone()
        if row is None:
            return None
        task = dict(row, import_only=json.loads(row["batch"])["import_only"])
        if not task["master"]:
            series = json.loads(row["payload"])
            indices = [ep["index"] for ep in series["episodes"]]
            plan = intake.draft(series["title"], indices[0], [f"{i}.mp4" for i in indices],
                                manual=True, source=row["source"])
            master = task["master"] = db.add_in(con, plan, now=now)
            options = series["options"] or {}
            ranges = {side: opt["range"] for side, opt in options.items()
                      if side in ("mix", "highlights") and opt["max_files"]}
            link_task(con, task_id, master, "master", now,
                      dict(master_id=master, first=indices[0], last=indices[-1], ranges=ranges))
            _transition(con, task, "importing", now)
        return task


def _download(c, key, index, url, owner, now):
    db = c.db

    def budget():
        try:
            claim = claim_transfer_attempt(db, owner, now)
        except StoreError as exc:
            if exc.code == "RETRY_EXHAUSTED":
                return False
            raise
        if claim["delay"]:
            sleep(claim["delay"])
        return True

    while budget():
        transfer = Transfer(db, owner, "public", index)
        try:
            with closing(remote(url, index, transfer, retry_budget=budget)) as stream:
                return intake.receive(db.sources / key, index, stream, library=c.library)
        except TransferError as exc:
            if not exc.retryable:
                raise StoreError(exc.code) from None
    raise StoreError("RETRY_EXHAUSTED")


def _local(c, key, index, path, roots, identity, owner):
    with open_file(path, roots, identity) as f:
        transfer = Transfer(c.db, owner, "upload", index)
        transfer.begin()
        try:
            return intake.receive(c.db.sources / key, index, iter(lambda: f.read(1024**2), b""),
                                  identity["size"], transfer.observe, library=c.library)
        finally:
            transfer.finish()


def _collect(c, row, ep, roots, now):
    db, key, index = c.db, row["master"], ep["index"]
    kind = "plan" if row["plan_id"] else "manifest"
    snapshot = load_snapshot(db, row["snapshot_id"], kind, now)
    src = snapshot["source"] if kind == "plan" else snapshot
    file = next(item for item in src["files"] if item["file_ref"] == ep["file_ref"])
    local = row["source"] == "files"
    if local:
        path = Path(src["root"]) / file["relative_path"]
        identity = check_file(path, roots, file["identity"])
    else:
        identity = file["address_sha256"]
        url = resolve_link({**src["workbook"], **file}, index, roots)
    op = transfer_operation(db, row["op"], identity, json.loads(row["payload"])["title"],
                            index, "upload" if local else "download", now)
    row["transfer"] = op["id"]
    owner = op["owner_id"]
    if owner:
        with db.tx(False) as con:
            parent = con.execute(
                "SELECT o.state,l.desk_task,i.code FROM mcp_operations o JOIN mcp_links l "
                "ON l.task_id=o.task_id AND l.kind='master' LEFT JOIN mcp_issues i ON i.op_id=o.id AND i.state='open' "
                "WHERE o.id=?", (owner,),
            ).fetchone()
        if parent["state"] == "failed":
            raise StoreError(parent["code"] or "INVALID_SOURCE")
        if parent["state"] != "completed":
            return False
        master = parent["desk_task"]
        if not verify_receipt(db, master, index):
            raise StoreError("SOURCE_CHANGED")
        path = db.sources / master / f"{index}.media"
        info = _local(c, key, index, path, (db.sources,), check_file(path, (db.sources,), None), op["id"])
        parent_receipt = _receipts(db, master)[index]
        if info["sha256"] != parent_receipt["sha256"]:
            raise StoreError("SOURCE_CHANGED")
        intake.bind_receipt(info, parent_receipt)
    else:
        if local:
            delay = claim_transfer_attempt(db, op["id"], now)["delay"]
            if delay:
                sleep(delay)
            info = _local(c, key, index, path, roots, identity, op["id"])
        else:
            info = _download(c, key, index, url, op["id"], now)
    with db.tx() as con:
        db.event(con, key, "received", index=index, transfer_id=op["id"], **info)
        # A completed transfer no longer consumes the budget of a later instruction.
        con.execute("UPDATE mcp_operations SET state='completed',work_key=NULL,updated=?,"
                    "revision=revision+1 WHERE id=?", (now, op["id"]))
        bump(con, row["batch_id"], now)
    return True


def _advance(c, row, roots, now):
    db, key = c.db, row["master"]
    folder = db.sources / key
    folder.mkdir(exist_ok=True)
    native = db.view(key)
    receipts = _receipts(db, key)
    # Check pre-crash receipts before fetching more. Within a live import, publish
    # rehashes the whole series once at seal, avoiding quadratic reads per episode.
    checked = vars(db).setdefault("_checked_imports", set())
    if key not in checked:
        if not all(verify_receipt(db, key, index) for index in receipts):
            raise StoreError("SOURCE_CHANGED")
        checked.add(key)
    expected = {f"{i}.media" for i in receipts}
    for path in folder.iterdir():
        if path.suffix in (".media", ".part") and path.name not in expected:
            orphan = path.with_name(uuid4().hex + ".orphan")
            path.rename(orphan)
            db.record(key, "orphan", name=orphan.name)
    plan = native["plan"]
    for ep in json.loads(row["payload"])["episodes"]:
        if ep["index"] not in receipts:
            if native["sealed"]:
                raise StoreError("SOURCE_CHANGED")
            return _collect(c, row, ep, roots, now)

    for ep in plan["episodes"]:
        intake.bind_receipt(ep, receipts[ep["episode_index"]])
    if len({ep["sha256"] for ep in plan["episodes"]}) != len(plan["episodes"]):
        raise StoreError("INVALID_SOURCE")
    published = intake.publish(folder, plan, library=c.library)
    if any(ep["size"] != receipts[ep["episode_index"]]["size"] for ep in published["episodes"]):
        raise StoreError("SOURCE_CHANGED")
    if native["sealed"]:
        if published["fingerprint"] != plan["fingerprint"]:
            raise StoreError("SOURCE_CHANGED")
    else:
        db.seal(key, published)
    with db.tx() as con:
        _transition(con, row, "ready" if row["import_only"] else "queued", now,
                    published["fingerprint"])
    checked.discard(key)
    return True


def import_step(c: "Coordinator", task_id: str, roots: tuple[Path, ...], now: float) -> bool:
    db = c.db
    with db.locks[task_id]:
        row = _bind(db, task_id, now)
        if row is None:
            return False
        with db.locks[row["master"]]:
            try:
                return _advance(c, row, roots, now)
            except (StoreError, intake.Gate, OSError) as exc:
                vars(db).get("_checked_imports", set()).discard(row["master"])
                code = exc.code if isinstance(exc, StoreError) else (
                    "SOURCE_CHANGED" if isinstance(exc, intake.Changed) else "INVALID_SOURCE")
                with db.tx() as con:
                    con.execute("UPDATE mcp_operations SET state='failed',revision=revision+1,"
                                "work_key=CASE WHEN ? THEN work_key END, updated=? "
                                "WHERE task_id=? AND kind='transfer' AND state!='completed'",
                                (code == "RETRY_EXHAUSTED", now, task_id))
                    _transition(con, row, "failed", now, error=code)
                return True
