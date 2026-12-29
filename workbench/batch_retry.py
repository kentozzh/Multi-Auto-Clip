"""Persistent retry admission for logical MCP operations."""

import json
import re
from typing import TYPE_CHECKING, get_args
from uuid import uuid4

from .batch_store import StoreError, bump
from .intake import stamp
from .mcp_contract import RecoverIssue, RetryPolicy

if TYPE_CHECKING:
    from .ledger import Ledger


BACKOFF = (2, 5, 15)
_KINDS = {field.removesuffix("_retries"): field for field in RetryPolicy.model_fields}
_ACTIONS = frozenset(get_args(RecoverIssue.model_fields["action"].annotation))


def _operation(con, op_id):
    row = con.execute(
        "SELECT o.*,t.batch_id FROM mcp_operations o JOIN mcp_tasks t ON t.id=o.task_id "
        "WHERE o.id=?", (op_id,),
    ).fetchone()
    if row is None:
        raise StoreError("NOT_FOUND")
    return row


def _owner(con, op_id):
    operation = _operation(con, op_id)
    if operation["owner_id"] is not None:
        return _operation(con, operation["owner_id"])
    return operation


def _policy(payload):
    return RetryPolicy.model_validate(payload.get("retry_policy", {})).model_dump()


def transfer_operation(db: "Ledger", import_op_id: str, source_id: object,
                       series: str, index: int, direction: str, now: float) -> dict:
    """Bind a task's episode transfer to the first accepted operation for this identity."""
    work_key = stamp([source_id, series, index, direction])
    with db.tx(write=True) as con:
        parent = _operation(con, import_op_id)
        if parent["kind"] != "import":
            raise StoreError("INVALID_SOURCE")
        existing = con.execute(
            "SELECT id,owner_id,payload FROM mcp_operations "
            "WHERE task_id=? AND kind='transfer' AND work_key=?", (parent["task_id"], work_key),
        ).fetchone()
        if existing is not None:
            return dict(id=existing["id"], owner_id=existing["owner_id"],
                        retry_policy=_policy(json.loads(existing["payload"])))
        owner = con.execute(
            "SELECT id,payload FROM mcp_operations WHERE kind='transfer' "
            "AND work_key=? AND owner_id IS NULL", (work_key,),
        ).fetchone()
        policy = _policy(json.loads((owner or parent)["payload"]))
        op_id = str(uuid4())
        owner_id = owner["id"] if owner else None
        con.execute(
            "INSERT INTO mcp_operations(id,task_id,kind,state,work_key,owner_id,created,updated,payload) "
            "VALUES (?,?,'transfer',?,?,?,?,?,?)",
            (op_id, parent["task_id"], "subscribed" if owner else "queued", work_key,
             owner_id, now, now, json.dumps(dict(retry_policy=policy, index=index,
                                                 direction=direction))),
        )
        bump(con, parent["batch_id"], now)
        return dict(id=op_id, owner_id=owner_id, retry_policy=policy)


def _claim(con, operation, kind, now, *, initial=False):
    payload = json.loads(operation["payload"])
    policy = _policy(payload)
    limit = policy[_KINDS[kind]]
    counters = payload.setdefault("retry_used", {})
    used = counters.get(kind, 0)
    if initial and "transfer_started" not in payload:
        payload["transfer_started"] = now
        delay = 0
    else:
        if used >= limit:
            raise StoreError("RETRY_EXHAUSTED")
        delay = BACKOFF[used]
        used += 1
        counters[kind] = used
    payload["retry_policy"] = policy
    op_id = operation["id"]
    con.execute("UPDATE mcp_operations SET payload=?,updated=?,revision=revision+1 WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), now, op_id))
    bump(con, operation["batch_id"], now)
    return dict(op_id=op_id, used=used, remaining=limit - used, limit=limit, delay=delay)


def claim_retry_in(con, op_id, kind, now):
    """Reserve one extra attempt in an open write transaction."""
    if kind not in _KINDS:
        raise ValueError("INVALID_RETRY_KIND")
    return _claim(con, _owner(con, op_id), kind, now)


def claim_retry(db: "Ledger", op_id: str, kind: str, now: float) -> dict:
    """Reserve one extra attempt, following a subscription back to its producer."""
    with db.tx(write=True) as con:
        return claim_retry_in(con, op_id, kind, now)


def claim_transfer_attempt(db: "Ledger", op_id: str, now: float) -> dict:
    """Reserve the first transfer or an extra attempt before opening a stream."""
    with db.tx(write=True) as con:
        operation = _owner(con, op_id)
        if operation["kind"] != "transfer":
            raise ValueError("INVALID_RETRY_KIND")
        if "transfer_started" in json.loads(operation["payload"]):
            from .batch_recovery import consume_transfer
            ticket = consume_transfer(con, operation, now)
            if ticket:
                return ticket
        return _claim(con, operation, "transfer", now, initial=True)


def record_issue_in(con, op_id, code, actions, now):
    """Record an open issue and update its allowed actions in the caller's transaction."""
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) or any(a not in _ACTIONS for a in actions):
        raise ValueError("INVALID_ISSUE")
    operation = _operation(con, op_id)
    payload = {"actions": list(dict.fromkeys(actions))}
    row = con.execute(
        "SELECT id,payload FROM mcp_issues WHERE op_id=? AND code=? AND state='open'",
        (op_id, code),
    ).fetchone()
    if row is None:
        issue_id = str(uuid4())
        con.execute(
            "INSERT INTO mcp_issues(id,task_id,op_id,code,state,created,updated,payload) "
            "VALUES (?,?,?,?,'open',?,?,?)",
            (issue_id, operation["task_id"], op_id, code, now, now, json.dumps(payload)),
        )
    else:
        issue_id = row["id"]
        existing = json.loads(row["payload"])
        if existing.get("actions") == payload["actions"]:
            return issue_id
        existing.update(payload)
        con.execute("UPDATE mcp_issues SET payload=?,updated=?,revision=revision+1 WHERE id=?",
                    (json.dumps(existing, ensure_ascii=False), now, issue_id))
    bump(con, operation["batch_id"], now)
    return issue_id


def record_issue(db: "Ledger", op_id: str, code: str, actions: list[str], now: float) -> str:
    """Create or reuse an open issue for an operation and error code."""
    with db.tx(write=True) as con:
        return record_issue_in(con, op_id, code, actions, now)
