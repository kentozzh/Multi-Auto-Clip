"""Reserve sealed production units and pin their native dependencies until publication."""

import json
from uuid import uuid4

from .batch_history import claim_history, find_many, unchanged, work_key
from .batch_store import StoreError, bump
from .control import Coordinator
from .ledger import Ledger
from .retention import Retention


def homes(c):
    root = c.db.root.resolve()
    if c.device == "cpu":
        peer = root.name.removesuffix("-cpu") if root.name.endswith("-cpu") else root.name + "-gpu"
        return dict(cpu=root, gpu=root.with_name(peer))
    return dict(gpu=root, cpu=root.with_name(root.name + "-cpu"))


def _units(options):
    for first, last in options["mix"]["windows"]:
        yield dict(kind="mix", first=first, last=last)
    h = options["highlights"]
    if h["max_files"]:
        yield dict(kind="highlights", **h["range"], variants=h["variants"], target=h["target_count"])


def _existing(con, task_id):
    rows = con.execute("""SELECT * FROM mcp_operations WHERE task_id=?
        AND kind IN ('mix','highlights') ORDER BY rowid""", (task_id,))
    return [dict(json.loads(row["payload"]), id=row["id"], task_id=task_id, kind=row["kind"],
                 state=row["state"], owner_id=row["owner_id"], work_key=row["work_key"])
            for row in rows]


def _snapshot(con, task_id):
    return con.execute("""SELECT t.batch_id,t.revision,t.payload,t.fingerprint,b.payload config,s.plan
        FROM mcp_tasks t JOIN mcp_batches b ON b.id=t.batch_id
        JOIN mcp_links l ON l.task_id=t.id AND l.kind='master'
        JOIN series s ON s.id=l.desk_task
        WHERE t.id=? AND t.state='queued' AND t.fingerprint IS NOT NULL AND s.sealed=1""",
                       (task_id,)).fetchone()


def _insert(con, task_id, now, plan, policy, unit, result):
    action = result["action"]
    state = {"produce": "queued", "follow": "subscribed", "reuse": "reused",
             "conflict": "skipped"}[action]
    origin = {k: v for k, v in result.items() if k not in ("versions", "action")}
    payload = dict(unit=unit, action=action, origin=origin, retry_policy=policy)
    key = owner = None
    if action == "produce":
        history = claim_history(plan, unit)
        payload["history"] = history
        key = work_key(plan, unit, history["binding"])
    elif action == "follow" and "op_id" in origin:
        owner = origin["op_id"]
        raw = con.execute("SELECT payload FROM mcp_operations WHERE id=?", (owner,)).fetchone()[0]
        payload["retry_policy"] = json.loads(raw)["retry_policy"]
    elif action in ("reuse", "follow") and origin["device"] == plan["device"]:
        con.execute("INSERT OR IGNORE INTO mcp_analysis_holds VALUES (?,?)",
                    (origin["desk_task"], task_id))
    elif action == "conflict":
        payload["reason"] = "HISTORY_CONFLICT"
    con.execute("""INSERT INTO mcp_operations
        (id,task_id,kind,state,work_key,owner_id,created,updated,payload)
        VALUES (?,?,?,?,?,?,?,?,?)""",
                (str(uuid4()), task_id, unit["kind"], state, key, owner, now, now, json.dumps(payload)))


def reserve(c: Coordinator, task_id: str, now: float) -> list[dict]:
    db = c.db
    paths = homes(c)
    for _ in range(3):
        with db.tx(False) as con:
            existing = _existing(con, task_id)
            row = _snapshot(con, task_id)
        if existing or not row:
            return existing
        config = json.loads(row["config"])
        if config["device"] != c.device or config["bindings"] != c.bindings:
            raise StoreError("DEVICE_MISMATCH")
        plan = dict(json.loads(row["plan"]), device=c.device, bindings=config["bindings"])
        if row["fingerprint"] != plan["fingerprint"]:
            raise StoreError("SOURCE_CHANGED")
        units = list(_units(json.loads(row["payload"])["options"]))
        results = find_many(paths, plan, units)
        versions = results[0].get("versions")
        # Serialize against pruning through the point at which the analysis holds commit.
        with db.locks["mcp-analysis"], db.tx() as con:
            if _snapshot(con, task_id) != row:
                continue
            if versions and not unchanged(con, paths, c.device, versions):
                continue
            for unit, result in zip(units, results, strict=True):
                _insert(con, task_id, now, plan, config["retry_policy"], unit, result)
            con.execute("UPDATE mcp_tasks SET revision=revision+1,updated=? WHERE id=?", (now, task_id))
            bump(con, row["batch_id"], now)
            return _existing(con, task_id)
    # Busy history. Leave queued for the next runner pass, with no partial claims.
    return []


def release_holds(db: Ledger, task_id: str, now: float) -> None:
    """Release only after final verification/selection and publication at this revision."""
    with db.tx() as con:
        ready = con.execute("""SELECT 1 FROM mcp_holds h JOIN mcp_tasks t ON t.id=h.task_id
            JOIN mcp_batches b ON b.id=t.batch_id
            JOIN mcp_reports r ON r.batch_id=b.id AND r.revision=b.revision
            WHERE h.task_id=? AND t.state IN ('completed','partial','failed','skipped')
              AND b.state IN ('completed','partial','failed')
              AND NOT EXISTS (SELECT 1 FROM mcp_operations o WHERE o.task_id=t.id
                AND o.state NOT IN ('completed','partial','failed','skipped','reused','cancelled'))
              AND NOT EXISTS (SELECT 1 FROM mcp_links l JOIN attempts a ON a.task=l.desk_task
                WHERE l.task_id=t.id AND a.state NOT IN ('done','rejected','cancelled'))
              AND NOT EXISTS (SELECT 1 FROM mcp_issues i WHERE i.task_id=t.id AND i.state='open'
                AND json_array_length(i.payload,'$.actions')>0)""", (task_id,)).fetchone()
        if not ready:
            return
        keys = con.execute("SELECT DISTINCT desk_task FROM mcp_protected WHERE task_id=?",
                           (task_id,)).fetchall()
        con.execute("DELETE FROM mcp_analysis_holds WHERE task_id=?", (task_id,))
        con.execute("DELETE FROM mcp_holds WHERE task_id=?", (task_id,))
        for key, in keys:
            # Unsubmitted masters have no terminal attempt. Keep their ledger/evidence
            # while releasing the private media links through normal maintenance.
            con.execute("""INSERT OR IGNORE INTO retention(task,ended)
                SELECT id,? FROM series WHERE id=? AND sealed=1 AND submitted IS NULL
                AND NOT EXISTS (SELECT 1 FROM attempts WHERE task=series.id)
                AND NOT EXISTS (SELECT 1 FROM mcp_protected WHERE desk_task=series.id)""",
                        (now, key))
            Retention.schedule(con, key)
    if db.retention:
        db.retention.wake.set()
