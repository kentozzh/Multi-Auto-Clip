"""Register native work atomically. Only the desk Coordinator performs network I/O."""

import json

from .batch_claims import reserve
from .batch_history import work_key
from .batch_plan import windows
from .batch_store import StoreError, bump, link_task
from .contracts import check, options
from .control import Coordinator, ordered
from .intake import stamp
from .ledger import pack


def _slice(parent, first, last):
    offset = first - parent["first"]
    episodes = parent["episodes"][offset:offset + last - first + 1]
    check(0 <= offset and first <= last and len(episodes) == last - first + 1
          and all(e["episode_index"] == i for i, e in enumerate(episodes, first))
          and stamp(parent["episodes"]) == parent["fingerprint"])
    return dict(title=parent["title"], source="history", first=first, episodes=episodes,
                bytes=sum(e["size"] for e in episodes), fingerprint=stamp(episodes))


def combo_plan(parent: dict, first: int, last: int) -> dict:
    """A standalone enhanced job. Never a focused remake or a batch of subwindows."""
    check(2 <= last - first + 1 <= 4)
    plan = _slice(parent, first, last)
    plan["combo"] = dict(first=first, last=last, bundle_hash=stamp(ordered(plan)))
    return plan


def _orders(parent, settings, ops):
    mix, high = settings["mix"], settings["highlights"]
    a = [op for op in ops if op["kind"] == "mix"]
    b = [op for op in ops if op["kind"] == "highlights"]
    if a:
        spans = [(op["unit"]["first"], op["unit"]["last"]) for op in a]
        if spans == windows(**mix["range"], count=None):
            both = b and high["range"] == mix["range"]
            yield _slice(parent, **mix["range"]), a + b if both else a
            if both:
                return
        else:
            for span, op in zip(spans, a, strict=True):
                yield combo_plan(parent, *span), [op]
    if b:
        yield _slice(parent, **high["range"]), b


def _register(c, con, task, plan, group, settings, now):
    a = group[0]["kind"] == "mix"
    b = group[-1]["kind"] == "highlights"
    h = settings["highlights"]
    mode = settings["schedule"] if a and b else "sequential"
    choice = options(plan, a, b, h["target_count"] if b else 0, h["variants"] if b else [],
                     mode, (mode,))
    check(len(group) == choice["total"] + int(b))
    ref = dict(task_id=task["id"], master_id=task["master"], first=plan["first"],
               last=plan["episodes"][-1]["episode_index"], device=c.device)
    plan["managed"] = ref
    db = c.db
    key = db.add_in(con, plan, now=now)
    kind = "dual" if a and b else group[0]["kind"]
    link_task(con, task["id"], key, "combo" if plan.get("combo") else kind, now, ref)
    con.execute("UPDATE series SET sealed=1 WHERE id=?", (key,))
    db.event(con, key, "sealed", fingerprint=plan["fingerprint"])
    db.confirm_in(con, key, plan["fingerprint"], choice, c.bindings)
    aids = dict(con.execute("SELECT side,id FROM attempts WHERE task=?", (key,)).fetchall())
    for op in group:
        side = "a" if op["kind"] == "mix" else "b"
        aid = aids[side]
        origin = dict(device=c.device, source="mcp", desk_task=key, attempt_id=aid,
                      task_id=task["id"], side=side, batch=None)
        check(op["work_key"] == work_key(plan, op["unit"], c.bindings[side]))
        check(con.execute("""UPDATE mcp_operations SET revision=revision+1, updated=?,
            payload=json_set(payload,'$.desk_task',?,'$.attempt_id',?,'$.origin',json(?))
            WHERE id=? AND state='queued' AND owner_id IS NULL AND work_key=?
              AND json_extract(payload,'$.desk_task') IS NULL""",
                          (now, key, aid, pack(origin), op["id"], op["work_key"])).rowcount == 1)


def dispatch_step(c: Coordinator, task_id: str, now: float) -> bool:
    """Durably hand one sealed series to Coordinator.serve, or directly to verification."""
    db = c.db
    with db.locks[task_id]:
        ops = reserve(c, task_id, now)
        if not ops:
            return False
        with db.tx() as con:
            task = con.execute("""SELECT t.*,b.payload config,l.desk_task master FROM mcp_tasks t
                JOIN mcp_batches b ON b.id=t.batch_id
                JOIN mcp_links l ON l.task_id=t.id AND l.kind='master'
                JOIN mcp_holds h ON h.task_id=t.id
                WHERE t.id=? AND t.state='queued' AND t.fingerprint IS NOT NULL""", (task_id,)).fetchone()
            if not task:
                return False
            config = json.loads(task["config"])
            if config["device"] != c.device or config["bindings"] != c.bindings:
                raise StoreError("DEVICE_MISMATCH")
            native = db._task(con, task["master"])
            parent = native["plan"]
            if not native["sealed"] or parent["fingerprint"] != task["fingerprint"]:
                raise StoreError("SOURCE_CHANGED")
            settings = json.loads(task["payload"])["options"]
            owned = [op for op in ops if op["action"] == "produce"]
            if any(op["state"] != "queued" or op.get("desk_task") for op in owned):
                return False
            for plan, group in _orders(parent, settings, owned):
                _register(c, con, task, plan, group, settings, now)
            con.execute("UPDATE mcp_tasks SET state=?,revision=revision+1,updated=? WHERE id=?",
                        ("running" if owned else "verifying", now, task_id))
            bump(con, task["batch_id"], now)
            return True


def sync_attempt(con, key, aid, now):
    """Mirror the native claim and receipt inside the same transaction as attempts."""
    row = con.execute("""SELECT a.state,a.batch,a.side,t.id,t.batch_id,s.choice FROM attempts a
        JOIN series s ON s.id=a.task
        JOIN mcp_links l ON l.desk_task=a.task JOIN mcp_tasks t ON l.task_id=t.id
        WHERE a.id=? AND a.task=?""", (aid, key)).fetchone()
    native = row["state"]
    state = {"waiting": "queued", "resource": "queued", "delayed": "queued",
             "active": "running", "paused": "blocked", "isolated": "unknown",
             "done": "verifying"}.get(native, native)
    changed = con.execute("""UPDATE mcp_operations SET state=?,updated=?,revision=revision+1,
        payload=json_set(payload,'$.native_state',?,'$.origin.batch',?)
        WHERE task_id=? AND json_extract(payload,'$.attempt_id')=?
          AND json_extract(payload,'$.desk_task')=? AND work_key IS NOT NULL
          AND (? != 'sending' OR state IN ('queued','blocked'))""",
                          (state, now, native, row["batch"], row["id"], aid, key, native)).rowcount
    if native == "sending":
        check(changed == (json.loads(row["choice"])["total"] if row["side"] == "a" else 1))
    if not changed:
        return
    done = not con.execute("""SELECT 1 FROM mcp_operations WHERE task_id=?
        AND kind IN ('mix','highlights') AND work_key IS NOT NULL AND owner_id IS NULL
        AND state NOT IN ('verifying','completed','failed','cancelled','partial')""",
                          (row["id"],)).fetchone()
    con.execute("""UPDATE mcp_tasks SET updated=?,revision=revision+1,
        state=CASE WHEN ? AND state='running' THEN 'verifying' ELSE state END WHERE id=?""",
                (now, done, row["id"]))
    bump(con, row["batch_id"], now)


def source_key(c, row, attempt):
    """Resolve a child only through its protected, sealed master and exact claims."""
    plan = row["plan"]
    ref = plan["managed"]
    side = attempt["side"]
    check(ref["device"] == c.device and row["bindings"] == c.bindings
          and row["sealed"] and attempt["action"] == "submit" and not plan.get("focus"))
    with c.db.tx(False) as con:
        link = con.execute("""SELECT t.fingerprint,l.payload FROM mcp_links l
            JOIN mcp_tasks t ON t.id=l.task_id JOIN mcp_holds h ON h.task_id=t.id
            JOIN mcp_links m ON m.task_id=t.id AND m.kind='master'
            WHERE l.desk_task=? AND t.id=? AND m.desk_task=?""",
                           (row["id"], ref["task_id"], ref["master_id"])).fetchone()
        master = c.db._task(con, ref["master_id"])
        receipts = {r[0]: (r[1], r[2]) for r in con.execute("""
            SELECT json_extract(details,'$.index'),json_extract(details,'$.size'),
                   json_extract(details,'$.sha256') FROM events
            WHERE task=? AND type='received' ORDER BY rowid""", (ref["master_id"],))}
        ops = con.execute("""SELECT payload,work_key FROM mcp_operations
            WHERE task_id=? AND owner_id IS NULL AND work_key IS NOT NULL
            AND json_extract(payload,'$.attempt_id')=? AND json_extract(payload,'$.desk_task')=?
            ORDER BY rowid""", (ref["task_id"], attempt["id"], row["id"])).fetchall()
    check(link and json.loads(link["payload"]) == ref and master["sealed"]
          and link["fingerprint"] == master["plan"]["fingerprint"] and ops)
    first, last = ref["first"], ref["last"]
    build = combo_plan if plan.get("combo") else _slice
    check(plan == dict(build(master["plan"], first, last), managed=ref))
    check(all(receipts.get(ep["episode_index"]) == (ep["size"], ep["sha256"])
              for ep in plan["episodes"]))
    choice = row["choice"]
    units = []
    for raw, key in ops:
        unit = json.loads(raw)["unit"]
        check(key == work_key(plan, unit, attempt["binding"]))
        units.append(unit)
    if side == "a":
        spans = [(first, last)] if plan.get("combo") else windows(first, last, None)
        check(len(spans) == choice["total"] and units == [
            dict(kind="mix", first=i, last=j) for i, j in spans])
    else:
        check(not plan.get("combo") and len(units) == 1)
        unit = units[0]
        check(unit["kind"] == "highlights" and (unit["first"], unit["last"]) == (first, last)
              and sorted(unit["variants"]) == choice["variants"] and unit["target"] == choice["target"])
    return ref["master_id"]
