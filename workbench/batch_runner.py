"""Drive the device-local batch ledger. Only Coordinator.serve sends native work."""

import json
import logging
import sqlite3
import time
from pathlib import Path
from threading import Event, Thread

from .batch_claims import release_holds
from .batch_dispatch import dispatch_step
from .batch_import import import_step
from .batch_outputs import verify_outputs
from .batch_recovery import recovery_step
from .batch_report import SETTLED, aggregate_state, publish_report
from .batch_retry import record_issue_in
from .batch_store import StoreError, bump
from .control import Coordinator
from .intake import Gate
from .ledger import Ledger
from .manifest import _pin, open_file
from .retention import expire_snapshots


LOG = logging.getLogger(__name__)
_PENDING = """NOT EXISTS (SELECT 1 FROM mcp_reports r
    WHERE r.batch_id=b.id AND r.revision=b.revision)"""


def configured_roots(base: Path) -> tuple[Path, ...]:
    """Read one shared allow-list at desk startup. Reject the entire list on error."""
    try:
        with open_file(base / "mcp-config.json", (base,), None) as stream:
            values = json.load(stream)["roots"]
        if not isinstance(values, list) or not all(isinstance(r, str) and "\x00" not in r for r in values):
            return ()
        roots = tuple(map(Path, values))
        for root in roots:
            with _pin(root, (root,), directory=True):
                pass
        return roots
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return ()


def busy(db: Ledger) -> bool:
    """Include the gap between native completion and durable report publication."""
    try:
        with db.tx(False) as con:
            if con.execute(f"SELECT 1 FROM mcp_batches b WHERE {_PENDING} LIMIT 1").fetchone():
                return True
        return bool(db.keys(active=True))
    except sqlite3.Error as exc:
        LOG.warning("Idle check deferred (%s)", type(exc).__name__)
        return True


def restore(db: Ledger) -> None:
    """Called with the process lock before any worker, transfer or cleanup."""
    db.recover()
    # Claims and subscriptions already live in the ledger. Reassert their
    # master pins without re-running history lookup or reviving cancelled drafts.
    with db.tx() as con:
        con.execute("""INSERT OR IGNORE INTO mcp_holds
            SELECT t.id FROM mcp_tasks t JOIN mcp_links l ON l.task_id=t.id
            JOIN mcp_batches b ON b.id=t.batch_id WHERE l.kind='master'
            AND t.state<>'skipped' AND (t.state IN ('queued','importing','running','verifying','blocked','ready')
                OR b.state='blocked' OR NOT EXISTS (SELECT 1 FROM mcp_reports r
                    WHERE r.batch_id=b.id AND r.revision=b.revision)
                OR EXISTS (SELECT 1 FROM mcp_issues i WHERE i.task_id=t.id AND i.state='open'
                    AND json_array_length(i.payload,'$.actions')>0))""")


def _attempt(stage, function, *args):
    # Failure of one series or locked report must not stop other work. Never
    # copy exception text (paths, credentials or signed URLs) into diagnostics.
    try:
        return function(*args)
    except Exception as exc:
        if not isinstance(exc, StoreError) or exc.code != "REVISION_CONFLICT":
            LOG.warning("Batch %s deferred (%s)", stage, type(exc).__name__)
        return False


def _imports(c, roots, now, stop):
    with c.db.tx(False) as con:
        tasks = con.execute("""SELECT id FROM mcp_tasks WHERE fingerprint IS NULL
            AND state IN ('queued','importing') ORDER BY rowid""").fetchall()
    changed = False
    for task, in tasks:
        if stop.is_set():
            break
        changed |= _attempt("import", import_step, c, task, roots, now if now is not None else time.time())
    return changed


def _dispatch(c, task, now):
    try:
        return dispatch_step(c, task, now)
    except StoreError as exc:
        if exc.code not in ("SOURCE_CHANGED", "DEVICE_MISMATCH"):
            raise
        code = exc.code
    except Gate:
        code = "INVALID_SOURCE"
    # The native registration transaction rolled back. Only terminalize
    # pre-dispatch work, never an attempt with a possibly missing receipt.
    with c.db.tx() as con:
        row = con.execute("""SELECT batch_id FROM mcp_tasks WHERE id=? AND state='queued'
            AND NOT EXISTS (SELECT 1 FROM mcp_links WHERE task_id=? AND kind<>'master')""",
                          (task, task)).fetchone()
        if not row:
            return False
        op = con.execute("""SELECT id FROM mcp_operations WHERE task_id=?
            AND kind IN ('mix','highlights','import') ORDER BY kind='import',rowid LIMIT 1""",
                         (task,)).fetchone()
        record_issue_in(con, op["id"], code, [], now)
        con.execute("""UPDATE mcp_operations SET state='failed',revision=revision+1,updated=?
            WHERE task_id=? AND kind IN ('mix','highlights') AND state<>'skipped'""", (now, task))
        con.execute("UPDATE mcp_tasks SET state='failed',revision=revision+1,updated=? WHERE id=?",
                    (now, task))
        bump(con, row["batch_id"], now)
    return True


def _work(c, now, stop):
    changed = _attempt("recovery", recovery_step, c, now)
    with c.db.tx(False) as con:
        tasks = con.execute("""SELECT id,state FROM mcp_tasks WHERE fingerprint IS NOT NULL
            AND state IN ('queued','running','blocked','verifying') ORDER BY rowid""").fetchall()
    for task, state in tasks:
        if stop.is_set():
            break
        if state == "queued":
            changed |= _attempt("dispatch", _dispatch, c, task, now)
        else:
            result = _attempt("verify", verify_outputs, c, task, now)
            changed |= bool(result and result["changed"])
    return changed


def _publish(db, now, stop):
    with db.tx(False) as con:
        pending = con.execute(f"""SELECT b.id,b.revision,b.state,group_concat(DISTINCT t.state)
            FROM mcp_batches b JOIN mcp_tasks t ON t.batch_id=b.id
            WHERE {_PENDING} GROUP BY b.id ORDER BY b.rowid""").fetchall()
    changed = False
    for batch, revision, stored, states in pending:
        if stop.is_set():
            return changed
        state = aggregate_state(states.split(","))
        # A successful reconciliation can finish an attempt immediately. Let
        # recovery close stale issues before publishing a new blocked state.
        if state == "blocked":
            with db.tx(False) as con:
                if con.execute("""SELECT 1 FROM mcp_tasks t JOIN mcp_issues i ON i.task_id=t.id
                    JOIN mcp_operations o ON o.id=i.op_id WHERE t.batch_id=? AND i.state='open'
                    AND i.code='SUBMISSION_UNKNOWN' AND o.state<>'unknown'""", (batch,)).fetchone():
                    continue
        if state in SETTLED:
            changed |= bool(_attempt("publish", publish_report, db, batch, now))
        elif state != stored:
            with db.tx() as con:
                if con.execute("UPDATE mcp_batches SET state=? WHERE id=? AND revision=?",
                               (state, batch, revision)).rowcount:
                    bump(con, batch, now)
                    changed = True
    # Separate pass covers a crash after publishing but before release. Avoid
    # repeatedly attempting release for ready, blocked or recheckable results.
    with db.tx(False) as con:
        held = con.execute("""SELECT t.id FROM mcp_holds h JOIN mcp_tasks t ON t.id=h.task_id
            JOIN mcp_batches b ON b.id=t.batch_id
            JOIN mcp_reports r ON r.batch_id=b.id AND r.revision=b.revision
            WHERE b.state IN ('completed','partial','failed')
              AND NOT EXISTS (SELECT 1 FROM mcp_issues i WHERE i.task_id=t.id AND i.state='open'
                    AND json_array_length(i.payload,'$.actions')>0)""").fetchall()
    for task, in held:
        if stop.is_set():
            break
        if _attempt("release", release_holds, db, task, now) is None:
            with db.tx(False) as con:
                changed |= not con.execute("SELECT 1 FROM mcp_holds WHERE task_id=?", (task,)).fetchone()
    return changed


def step(c: Coordinator, roots: tuple[Path, ...], now: float) -> bool:
    """One synchronous pass, without any native dispatch or native polling."""
    stop = Event()
    changed = _work(c, now, stop)
    changed |= _imports(c, roots, now, stop)
    changed |= _publish(c.db, now, stop)
    expire_snapshots(c.db, now)
    return changed


def serve(c: Coordinator, roots: tuple[Path, ...], stop: Event) -> None:
    """One batch driver and one serial transfer worker, both owned by the desk."""
    def receive():
        while not stop.is_set():
            if not _attempt("receive", _imports, c, roots, None, stop):
                stop.wait(0.5)

    importer = Thread(target=receive, name="desk-import")
    importer.start()
    try:
        expires = 0
        while not stop.is_set():
            changed = _attempt("work", _work, c, time.time(), stop)
            changed |= _attempt("settle", _publish, c.db, time.time(), stop)
            if time.monotonic() >= expires:
                _attempt("expiry", expire_snapshots, c.db, time.time())
                expires = time.monotonic() + 60
            stop.wait(0.1 if changed else 0.5)
    finally:
        stop.set()
        importer.join()
