"""Device-local MCP read models. Only frozen cursor pages are written by queries."""

import asyncio
import json
import time
from collections import Counter
from datetime import datetime, timezone
from uuid import UUID

from .batch_claims import _units
from .batch_plan import windows
from .batch_report import SETTLED, _charges, _costs, _deduplicate, summarize
from .batch_store import StoreError, cursor_snapshot, load_snapshot, page, save_snapshot
from .contracts import outcome
from .ledger import Ledger, decode
from .mcp_contract import RetryPolicy, validate_call
from .progress import metrics


def _iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def _fresh(updated, state, now):
    return dict(updated_at=_iso(updated), stale=state not in SETTLED and now - updated > 60)


def _batch(db, con, ref, now):
    report = summarize(db, {"batch_id": ref}, now, con=con)
    batch = con.execute("SELECT updated,source FROM mcp_batches WHERE id=?", (ref,)).fetchone()
    # Task completion can precede the report commit. Only a current receipt
    # makes the settled state visible, including for ready imports.
    pending = report["settled"] and not report["paths"]
    state = "verifying" if pending else report["state"]
    counts = Counter(t["state"] for t in report["series"])
    summary = dict(report["summary"], state=state, counts=dict(counts), costs=report["costs"],
                   historical_costs=report["historical_costs"], publication_pending=pending,
                   progress=dict(completed=sum(counts[s] for s in SETTLED), total=len(report["series"]),
                                 unknown_reason=None if report["settled"] else "WORK_IN_PROGRESS"))
    if pending:
        summary["finished_at"] = None
    meta = dict(batch_id=ref, state=state, revision=report["revision"], source=batch["source"],
                settled=report["settled"] and not pending, summary=summary,
                **_fresh(batch["updated"], state, now))
    return meta, report


def project(db: Ledger, batch_id: str, now: float) -> dict:
    with db.tx(False) as con:
        return _batch(db, con, batch_id, now)[0]


def _issues(con, args):
    ref = args["batch_id"]
    batch = con.execute("SELECT payload FROM mcp_batches WHERE id=?", (ref,)).fetchone()
    if not batch:
        raise StoreError("NOT_FOUND")
    task = args.get("task_id")
    if task and not con.execute("SELECT 1 FROM mcp_tasks WHERE id=? AND batch_id=?", (task, ref)).fetchone():
        raise StoreError("NOT_FOUND")
    status = args["status"]
    if not task and status != "resolved":
        for index, problem in enumerate(json.loads(batch[0])["issues"]):
            # Immutable preview diagnostics have no recovery record.
            yield dict(problem, batch_id=ref, issue_id=None, source_index=index, state="open",
                       revision=0, reason=problem["code"], used={}, remaining={}, actions=[], next_action=None)
    for row in con.execute("""SELECT i.*,o.kind,coalesce(owner.payload,o.payload) operation
            FROM mcp_issues i JOIN mcp_tasks t ON t.id=i.task_id
            LEFT JOIN mcp_operations o ON o.id=i.op_id
            LEFT JOIN mcp_operations owner ON owner.id=o.owner_id
            WHERE t.batch_id=? AND (? IS NULL OR i.task_id=?) AND (?='all' OR i.state=?)
            ORDER BY i.rowid""", (ref, task, task, status, status)):
        data = json.loads(row["payload"])
        op = json.loads(row["operation"] or "{}")
        policy = RetryPolicy.model_validate(op.get("retry_policy", {})).model_dump()
        limits = {k.removesuffix("_retries"): v for k, v in policy.items()} if row["operation"] else {}
        used = {k: op.get("retry_used", {}).get(k, 0) for k in limits}
        actions = data["actions"] if row["state"] == "open" else []
        yield dict(issue_id=row["id"], batch_id=ref, task_id=row["task_id"], operation_id=row["op_id"],
                   stage=row["kind"], code=row["code"], reason=row["code"], revision=row["revision"],
                   state=row["state"], used=used, remaining={k: limits[k] - used[k] for k in limits},
                   actions=actions, next_action=actions[0] if actions else None,
                   next_at=_iso(data.get("next_at")), blocked_by=data.get("blocked_by", []),
                   episode_index=op.get("index") if row["kind"] == "transfer" else None,
                   exhausted=data.get("exhausted", row["code"] == "RETRY_EXHAUSTED"),
                   pending=data.get("pending", False))


def _attempt(a):
    live = a["live"]
    cost = metrics(a)
    return dict(engine=a["side"], attempt=a["attempt"], state=a["state"],
                started_at=_iso(a["started"]), finished_at=_iso(a["finished"]),
                checked_at=_iso(a["checked"]), ready=live.get("ready", 0), closed=live.get("closed"),
                total=live.get("total"), estimated_cny=cost["cny"], calls=cost["calls"],
                partial=cost["partial"])


def _progress(summary, attempts, now):
    latest = {(a["task"], a["side"]): a for a in attempts}.values()
    reason = next((a["state"] for a in latest if a["state"] in ("resource", "delayed", "waiting")), None)
    state = summary["state"]
    if state in SETTLED:
        reason = None
    elif not reason:
        reason = "PROGRESS_UNKNOWN"
    summary["progress"] = dict(completed=summary["verified"], unknown_reason=reason,
                               reported_ready=sum(a["live"].get("ready", 0) for a in latest),
                               reason=reason, next_check_at=_iso(now + 2) if reason else None)


def _compact(row, issues):
    item = {k: v for k, v in row.items() if k not in ("files", "operations")}
    item["reasons"] = sorted(set(item["reasons"]) | {
        i["code"] for i in issues if i.get("task_id") == row["task_id"] and i["state"] == "open"})
    item["branches"] = dict(Counter(o["kind"] for o in row["operations"]))
    return item


def _managed(con, series, issues, now):
    task = series["task_id"]
    attempts = [decode(r) for r in con.execute("""SELECT a.* FROM mcp_links l JOIN attempts a
            ON a.task=l.desk_task WHERE l.task_id=? AND l.kind!='master' ORDER BY a.id""", (task,))]
    summary = _compact(series, issues)
    _progress(summary, attempts, now)
    transfers = con.execute("""SELECT count(DISTINCT json_extract(payload,'$.index')) FROM mcp_operations
        WHERE task_id=? AND kind='transfer' AND state='completed'""", (task,)).fetchone()[0]
    summary["progress"].update(received=transfers, episode_count=series["episode_count"])
    return summary, attempts


def _web(con, row, now, detail):
    ref = str(UUID(row["id"]))
    plan = json.loads(row["plan"])
    attempts = [decode(r) for r in con.execute("SELECT * FROM attempts WHERE task=? ORDER BY id", (row["id"],))]
    latest = list({a["side"]: a for a in attempts}.values())
    status = outcome(latest) if row["sealed"] else "待补素材"
    state = {"待确认": "ready", "待补素材": "blocked", "进行中": "running", "待处理": "blocked",
             "全部交付": "completed", "部分交付": "partial", "无合适成片": "completed",
             "待核实": "verifying"}.get(status, "failed")
    updated = max([row["created"], row["submitted"] or 0] + [
        a[k] or 0 for a in attempts for k in ("checked", "finished", "sent", "started")])
    item = dict(task_id=ref, batch_id=None, source="web", state=state, title=plan["title"],
                created_at=_iso(row["created"]), actions=[], **_fresh(updated, state, now))
    if not detail:
        return item
    choice = json.loads(row["choice"] or "{}")
    episodes = [dict(index=e["episode_index"]) for e in plan["episodes"]]
    units = []
    if "a" in choice.get("sides", []):
        first, last = episodes[0]["index"], episodes[-1]["index"]
        spans = [(first, last)] if plan.get("focus") else windows(first, last, None)
        units.extend(dict(kind="mix", first=i, last=j) for i, j in spans)
    if "b" in choice.get("sides", []):
        units.append(dict(kind="highlights", target=choice["target"], variants=choice["variants"]))
    meters = _deduplicate(_charges(ref, "web", attempts, []))
    summary = dict(title=item["title"], state=state, status=status, episode_count=len(episodes),
                   branches=choice.get("sides", []), verified=0, costs=_costs(meters, _iso(now)))
    _progress(summary, attempts, now)
    summary["progress"]["completed"] = summary["progress"]["reported_ready"]
    if status == "待补素材":
        summary["progress"]["unknown_reason"] = "INPUT_INCOMPLETE"
    return dict(item, summary=summary, fingerprint=plan.get("fingerprint")), _details(
        detail, episodes, attempts, units)


def _details(detail, episodes, attempts, units):
    if detail == "episodes":
        return [dict(index=e["index"]) for e in episodes]
    if detail == "attempts":
        return [_attempt(a) for a in attempts]
    return units


_WEB = "SELECT * FROM series s WHERE NOT EXISTS (SELECT 1 FROM mcp_links l WHERE l.desk_task=s.id)"


def _tasks(db, con, args, now):
    task, batch = args.get("task_id"), args.get("batch_id")
    rows = []
    for row in con.execute("""SELECT * FROM mcp_tasks WHERE (? IS NULL OR id=?)
                            AND (? IS NULL OR batch_id=?) ORDER BY rowid DESC""", (task, task, batch, batch)):
        ref = row["id"]
        payload = json.loads(row["payload"])
        actions = {a for i in con.execute("SELECT payload FROM mcp_issues WHERE task_id=? AND state='open'",
                                         (ref,)) for a in json.loads(i[0])["actions"]}
        if row["state"] == "ready" and row["fingerprint"]:
            actions.add("start_series")
        item = dict(task_id=ref, batch_id=row["batch_id"], state=row["state"], title=payload["title"],
                    source="mcp", created_at=_iso(row["created"]), actions=sorted(actions),
                    **_fresh(row["updated"], row["state"], now))
        if task:
            report = summarize(db, {"task_id": ref}, now, con=con)
            series = report["series"][0]
            if not series["operations"] and payload["options"]:
                series["operations"] = list(_units(payload["options"]))
            summary, attempts = _managed(con, series, report["issues"], now)
            summary["actions"] = item["actions"]
            return dict(item, fingerprint=row["fingerprint"], summary=summary), _details(
                args["detail"], payload["episodes"], attempts, series["operations"])
        rows.append(item)
    if task:
        try:
            key = UUID(task).hex
        except ValueError:
            raise StoreError("NOT_FOUND") from None
        web = con.execute(_WEB + " AND s.id=?", (key,)).fetchone()
        if not web:
            raise StoreError("NOT_FOUND")
        return _web(con, web, now, args["detail"])
    if not batch:
        rows.extend(_web(con, web, now, None) for web in con.execute(_WEB))
    rows.sort(key=lambda r: (datetime.fromisoformat(r["created_at"]), r["task_id"]), reverse=True)
    return {}, [r for r in rows if args.get("query", "").casefold() in r["title"].casefold()
                and args.get("state", r["state"]) == r["state"]]


def _read(db, con, name, args, now):
    if name in ("list_tasks", "get_task"):
        return _tasks(db, con, args, now)
    if name == "list_issues":
        return {}, list(_issues(con, args))
    if name == "get_batch":
        meta, report = _batch(db, con, args["batch_id"], now)
        rows = []
        for series in report["series"]:
            if args.get("state", series["state"]) == series["state"]:
                item, _ = _managed(con, series, report["issues"], now)
                rows.append(item)
        return meta, rows
    request = args.get("request_id")
    rows = []
    for (ref,) in con.execute("""SELECT id FROM mcp_batches WHERE (? IS NULL OR id IN
            (SELECT batch_id FROM mcp_requests WHERE request_id=?)) ORDER BY created DESC,rowid DESC""",
                              (request, request)):
        meta, report = _batch(db, con, ref, now)
        if args.get("state", meta["state"]) == meta["state"] and any(
                args.get("query", "").casefold() in s["title"].casefold() for s in report["series"]):
            rows.append(dict(meta, created_at=meta["summary"]["started_at"], costs=report["costs"]))
    return {}, rows


def query(db: Ledger, name: str, args: dict) -> dict:
    if name not in ("get_batch", "list_batches", "list_issues", "get_task", "list_tasks"):
        raise ValueError("unknown query")
    args = validate_call(name, args)
    now = time.time()
    ref = None
    if "cursor" in args:
        ref = cursor_snapshot(args["cursor"])
        snapshot = load_snapshot(db, ref, "page", now)
        meta, rows = snapshot["meta"], snapshot["rows"]
    else:
        with db.tx(False) as con:
            meta, rows = _read(db, con, name, args, now)
        if len(rows) > args["limit"]:
            ref = save_snapshot(db, "page", dict(meta=meta, rows=rows), now)
    return dict(meta, **page(rows, dict(args, tool=name), ref, db=db))


def _poll(db, ref, after, timeout):
    with db.tx(False) as con:
        row = con.execute("""SELECT b.revision,r.revision FROM mcp_batches b LEFT JOIN mcp_reports r
            ON r.batch_id=b.id AND r.revision=b.revision WHERE b.id=?""", (ref,)).fetchone()
        if not row:
            raise StoreError("NOT_FOUND")
        changed = row[0] > after
        if timeout or changed or row[1] is not None:
            meta, _ = _batch(db, con, ref, time.time())
            return dict(meta, changed=changed, next_poll_ms=0 if meta["settled"] else 2000)


async def wait_batch(db: Ledger, args: dict) -> dict:
    args = validate_call("wait_batch", args)
    deadline = time.monotonic() + args["timeout_s"]
    while True:
        reply = await asyncio.to_thread(_poll, db, args["batch_id"], args["after_revision"],
                                        time.monotonic() >= deadline)
        if reply is not None:
            return reply
        await asyncio.sleep(min(.25, max(0, deadline - time.monotonic())))
