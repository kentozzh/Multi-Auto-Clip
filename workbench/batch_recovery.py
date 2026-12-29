"""Recover managed work through durable issues. Only the Coordinator submits jobs."""

import json

from .batch_retry import BACKOFF, claim_retry_in, record_issue_in
from .batch_store import StoreError, bump
from .control import ACCOUNT_BLOCKED, Coordinator, ERRORS
from .intake import stamp
from .ledger import pack
from .mcp_contract import validate_call


def _issue(con, issue_id):
    return con.execute("""SELECT i.*,o.kind,o.payload operation,o.state op_state,o.owner_id,
        t.batch_id,t.state task_state FROM mcp_issues i JOIN mcp_operations o ON o.id=i.op_id
        JOIN mcp_tasks t ON t.id=o.task_id WHERE i.id=?""", (issue_id,)).fetchone()


def _save(con, issue, now, *, resolved=False, actions=(), **fields):
    data = dict(json.loads(issue["payload"]), actions=list(actions), **fields)
    con.execute("UPDATE mcp_issues SET state=?,payload=?,updated=?,revision=revision+1 WHERE id=?",
                ("resolved" if resolved else "open", pack(data), now, issue["id"]))
    bump(con, issue["batch_id"], now)


def _task(con, task, state, now, *, recheck=False):
    if con.execute("""UPDATE mcp_tasks SET state=?,updated=?,revision=revision+1 WHERE id=? AND state<>?
                    AND (state IN ('running','blocked','verifying') OR ?)""",
                   (state, now, task, state, recheck)).rowcount:
        batch = con.execute("SELECT batch_id FROM mcp_tasks WHERE id=?", (task,)).fetchone()[0]
        bump(con, batch, now)


def _remaining(data, kind):
    return data["retry_policy"][kind + "_retries"] - data.get("retry_used", {}).get(kind, 0)


def interrupted_transfers(con, now):
    """Run before starting the import loop, never against a live transfer."""
    for op in con.execute("""SELECT o.* FROM mcp_operations o JOIN mcp_tasks t ON t.id=o.task_id
            WHERE o.kind='transfer' AND o.owner_id IS NULL AND o.state='queued'
              AND t.state='importing' AND json_extract(o.payload,'$.transfer_started') IS NOT NULL"""):
        data = json.loads(op["payload"])
        if _remaining(data, "transfer") and "transfer_ticket" not in data:
            record_issue_in(con, op["id"], "TRANSFER_INTERRUPTED", ["retry_transfer"], now)


def consume_transfer(con, op, now):
    """T08 always checks receipts before reaching this admission point."""
    ticket = json.loads(op["payload"]).get("transfer_ticket")
    if ticket:
        con.execute("""UPDATE mcp_operations SET payload=json_remove(payload,'$.transfer_ticket'),
            updated=?,revision=revision+1 WHERE id=?""", (now, op["id"]))
        bump(con, op["batch_id"], now)
        return ticket
    issue = con.execute("""SELECT id FROM mcp_issues WHERE state='open'
        AND code='TRANSFER_INTERRUPTED' AND op_id=?""", (op["id"],)).fetchone()
    if issue:
        _save(con, _issue(con, issue["id"]), now, resolved=True)


def _attempt(con, issue):
    data = json.loads(issue["operation"])
    return con.execute("SELECT * FROM attempts WHERE task=? AND id=?",
                       (data.get("desk_task"), data.get("attempt_id"))).fetchone()


def _require(condition):
    if not condition:
        raise StoreError("REVISION_CONFLICT")


def _apply(c, con, issue, action, now):
    data = json.loads(issue["payload"])
    if action not in data["actions"]:
        if data.get("exhausted"):
            raise StoreError("RETRY_EXHAUSTED")
        raise StoreError("UNSUPPORTED_OPTIONS")
    if action == "recheck_delivery":
        _require(issue["kind"] in ("mix", "highlights") and
                 issue["op_state"] in ("failed", "partial", "blocked", "reused", "completed")
                 and issue["task_state"] in ("failed", "partial", "blocked", "completed"))
        native = _attempt(con, issue)
        _require((native and native["state"] == "done") or
                 (not native and json.loads(issue["operation"])["action"] in ("reuse", "follow")))
        con.execute("UPDATE mcp_operations SET state='verifying',revision=revision+1,updated=? WHERE id=?",
                    (now, issue["op_id"]))
        _task(con, issue["task_id"], "verifying", now, recheck=True)
    elif action == "retry_transfer":
        _require(issue["code"] == "TRANSFER_INTERRUPTED" and issue["kind"] == "transfer"
                 and not issue["owner_id"] and issue["op_state"] == "queued"
                 and issue["task_state"] == "importing")
        claim = claim_retry_in(con, issue["op_id"], "transfer", now)
        con.execute("UPDATE mcp_operations SET payload=json_set(payload,'$.transfer_ticket',json(?)) "
                    "WHERE id=?", (pack(claim), issue["op_id"]))
    else:
        a = _attempt(con, issue)
        _require(a and not issue["owner_id"])
        if action == "reconcile":
            _require(issue["code"] == "SUBMISSION_UNKNOWN" and a["state"] in ("unknown", "isolated"))
            claim_retry_in(con, issue["op_id"], "reconcile", now)
            _save(con, issue, now, pending=True)
            return
        _require(action == "resume" and issue["code"] == "ADMISSION_BLOCKED"
                 and a["state"] == "blocked" and not a["batch"] and a["sent"] is None)
        _require(not _uncertain(con))
        con.execute("UPDATE attempts SET state='waiting',why=NULL WHERE id=?", (a["id"],))
        c.db.event(con, a["task"], "waiting", id=a["id"])
        c.db._sync_operation(con, a["task"], a["id"])
        _task(con, issue["task_id"], "running", now)
    _save(con, issue, now, resolved=True)


def _check_admission(c, native):
    _require(native and native["state"] == "blocked")
    try:
        c.check_submission()
        c.client(native["side"], native["binding"], True)
    except ERRORS:
        raise StoreError("SERVICE_UNAVAILABLE") from None


def recover_issue(c: Coordinator, args: dict, now: float) -> dict:
    call = validate_call("recover_issue", args)
    with c.db.locks["mcp-recovery"]:
        return _recover(c, call, now)


def _recover(c, call, now):
    key = call.pop("request_id")
    digest = stamp(call)
    action = call["action"]
    # Probe service health outside SQLite. Revalidate the key and revision after the probe.
    checked = False
    while True:
        with c.db.tx() as con:
            previous = con.execute("SELECT * FROM mcp_requests WHERE request_id=?", (key,)).fetchone()
            if previous:
                if previous["name"] != "recover_issue" or previous["digest"] != digest:
                    raise StoreError("IDEMPOTENCY_CONFLICT")
                return json.loads(previous["result"])
            issue = _issue(con, call["issue_id"])
            if not issue:
                raise StoreError("NOT_FOUND")
            _require(issue["state"] == "open" and issue["revision"] == call["expected_revision"])
            if action != "resume" or checked or action not in json.loads(issue["payload"])["actions"]:
                _apply(c, con, issue, action, now)
                result = dict(issue_id=issue["id"], revision=issue["revision"] + 1)
                con.execute("""INSERT INTO mcp_requests(request_id,name,digest,batch_id,result,created)
                    VALUES (?,'recover_issue',?,?,?,?)""", (key, digest, issue["batch_id"], pack(result), now))
                return result
            native = _attempt(con, issue)
        _check_admission(c, native)
        checked = True


def _uncertain(con):
    return con.execute("""SELECT a.id,l.task_id FROM attempts a
        LEFT JOIN mcp_links l ON l.desk_task=a.task WHERE a.state IN ('unknown','isolated')
        AND a.attempt=(SELECT max(attempt) FROM attempts WHERE task=a.task AND side=a.side)""").fetchall()


def _retry_rejected(c, con, op, now):
    # The B endpoint's 507 is emitted before create_batch. No other failure or
    # native "retryable" hint certifies that the model has not already run.
    data = json.loads(op["payload"])
    retry = op["side"] == "b" and op["why"] == "HTTP 507" and not op["batch"]
    if retry and ("retry_at" in data or _remaining(data, "production")):
        if "retry_at" not in data:
            claim = claim_retry_in(con, op["id"], "production", now)
            con.execute("UPDATE mcp_operations SET payload=json_set(payload,'$.retry_at',?) WHERE id=?",
                        (now + claim["delay"], op["id"]))
        elif now >= data["retry_at"]:
            c.db._enqueue(con, op["desk"], op["side"], op["attempt"]+1, op["binding"], "submit")
            aid = con.execute("SELECT max(id) FROM attempts WHERE task=?", (op["desk"],)).fetchone()[0]
            con.execute("""UPDATE mcp_operations SET payload=json_set(json_remove(payload,'$.retry_at'),
                '$.attempt_id',?,'$.origin.attempt_id',?) WHERE id=?""", (aid, aid, op["id"]))
            c.db._sync_operation(con, op["desk"], aid)
        return
    record_issue_in(con, op["id"], "RETRY_EXHAUSTED" if retry else "SUBMISSION_REJECTED", [], now)
    con.execute("""UPDATE mcp_operations SET state='failed',updated=?,revision=revision+1
        WHERE task_id=? AND json_extract(payload,'$.attempt_id')=?""", (now, op["task_id"], op["aid"]))


def _sync(c, con, now):
    """One issue per native attempt (one A batch may own hundreds of windows)."""
    uncertain = _uncertain(con)
    active = set()
    jobs = []
    groups = {}
    for op in con.execute("""SELECT o.id,o.task_id,o.payload,o.state,a.id aid,a.state native,
            a.task desk,a.batch,a.why,a.side,a.binding,a.attempt,min(o.rowid)
        FROM mcp_operations o JOIN attempts a ON a.id=json_extract(o.payload,'$.attempt_id')
        WHERE o.kind IN ('mix','highlights') AND o.owner_id IS NULL AND o.work_key IS NOT NULL
          AND o.state IN ('unknown','blocked','rejected','cancelled','queued','sending','running')
        GROUP BY a.id ORDER BY a.id""").fetchall():
        groups.setdefault(op["task_id"], []).append(op)
        native = op["native"]
        if native in ("unknown", "isolated", "blocked", "paused"):
            code = {"blocked": "ADMISSION_BLOCKED", "paused": "NATIVE_PAUSED"}.get(
                native, "SUBMISSION_UNKNOWN")
            existing = con.execute("SELECT id FROM mcp_issues WHERE state='open' AND op_id=? AND code=?",
                                   (op["id"], code)).fetchone()
            if existing:
                ref = existing["id"]
            else:
                retryable = op["why"] in ("配额通道异常，暂停新分发", ACCOUNT_BLOCKED,
                                          "实例、版本或 worker 不可用", "增强策略 enhanced-1 不可用",
                                          "服务或母本暂不可用")
                actions = ["resume"] if native == "blocked" and retryable else []
                ref = record_issue_in(con, op["id"], code, actions, now)
            active.add(ref)
            issue = _issue(con, ref)
            payload = json.loads(issue["payload"])
            if native == "blocked":
                if not uncertain and payload["actions"] and now >= c.next.get(("resume", ref), issue["created"] + 15):
                    jobs.append(issue)
            elif native != "paused" and not payload.get("exhausted") and now >= payload.get("next_at", 0):
                jobs.append(issue)
        elif native in ("rejected", "cancelled"):
            _retry_rejected(c, con, op, now)

    # Include waiting work outside the affected series, and dependent subscriptions.
    followers = con.execute("""SELECT s.task_id,s.id FROM mcp_operations s
        LEFT JOIN mcp_operations o ON o.id=s.owner_id
        LEFT JOIN attempts a ON a.id=json_extract(s.payload,'$.origin.attempt_id')
        WHERE s.state='subscribed' AND s.kind IN ('mix','highlights') AND
        (o.state IN ('blocked','unknown') OR (o.id IS NULL AND a.state IN ('unknown','isolated','blocked','paused'))
         OR (? AND o.state='queued')) GROUP BY s.task_id""", (bool(uncertain),)).fetchall()
    waiting = {s["task_id"]: s["id"] for s in followers}
    for task, ops in groups.items():
        if uncertain and (idle := next((o for o in ops if o["state"] == "queued"), None)):
            waiting[task] = idle["id"]
    for task, op_id in waiting.items():
        ref = record_issue_in(con, op_id, "DISPATCH_BLOCKED", [], now)
        active.add(ref)
        issue = _issue(con, ref)
        sources = sorted({a["task_id"] for a in uncertain if a["task_id"]})
        if json.loads(issue["payload"]).get("blocked_by") != sources:
            _save(con, issue, now, blocked_by=sources)

    stale = con.execute("""SELECT i.id,i.task_id FROM mcp_issues i JOIN mcp_operations o ON o.id=i.op_id
        WHERE i.state='open' AND (i.code IN ('SUBMISSION_UNKNOWN','ADMISSION_BLOCKED',
            'NATIVE_PAUSED','DISPATCH_BLOCKED') OR (i.code='TRANSFER_INTERRUPTED' AND o.state<>'queued'))""")
    changed = set()
    for old in stale.fetchall():
        if old["id"] not in active:
            _save(con, _issue(con, old["id"]), now, resolved=True, pending=False)
            changed.add(old["task_id"])
    for task in groups.keys() | waiting.keys() | changed:
        states = {o[0] for o in con.execute("""SELECT state FROM mcp_operations WHERE task_id=?
            AND kind IN ('mix','highlights') AND owner_id IS NULL AND work_key IS NOT NULL""", (task,))}
        if states & {"running", "sending", "rejected"}:
            state = "running"
        elif task in waiting or states & {"unknown", "blocked"}:
            state = "blocked"
        elif "queued" in states:
            state = "running"
        else:
            state = "verifying"
        _task(con, task, state, now)
    return jobs


def _check_unknown(c, con, issue, now):
    """Persist consumption before the read so crashes cannot reset the budget."""
    payload = json.loads(issue["payload"])
    if payload.get("actions") and not payload.get("pending"):
        _apply(c, con, issue, "reconcile", now)
        issue = _issue(con, issue["id"])
    op = json.loads(issue["operation"])
    used = op.get("retry_used", {}).get("reconcile", 0)
    left = _remaining(op, "reconcile")
    _save(con, issue, now, pending=False, exhausted=not left,
          actions=["reconcile"] if left else [], next_at=now + BACKOFF[used] if left else None)
    return op["desk_task"], op["attempt_id"]


def _inspect(c, key, aid):
    with c.db.locks[key]:
        row = c.db.view(key)
        attempt = next((a for a in row["latest"] if a["id"] == aid), None)
        if not attempt or attempt["state"] not in ("unknown", "isolated"):
            return
        try:
            c.reconcile(row, attempt, auto=True)
        except ERRORS:
            pass  # Unverifiable. Retain ownership and the original attempt.


def recovery_step(c: Coordinator, now: float) -> bool:
    """Advance one due recovery without holding the database across service I/O."""
    with c.db.locks["mcp-recovery"]:
        with c.db.tx() as con:
            jobs = _sync(c, con, now)
            if not jobs:
                return bool(con.total_changes)
            issue = min(jobs, key=lambda i: i["updated"])
            if issue["code"] == "SUBMISSION_UNKNOWN":
                key, aid = _check_unknown(c, con, issue, now)
            else:
                native = _attempt(con, issue)
        if issue["code"] == "SUBMISSION_UNKNOWN":
            _inspect(c, key, aid)
        else:
            try:
                _check_admission(c, native)
            except StoreError:
                c.next["resume", issue["id"]] = now + 15
                return False
            else:
                c.next.pop(("resume", issue["id"]), None)
                with c.db.tx() as con:
                    if _issue(con, issue["id"])["revision"] == issue["revision"] and not _uncertain(con):
                        _apply(c, con, issue, "resume", now)
        return True
