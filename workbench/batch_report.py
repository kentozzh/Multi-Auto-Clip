"""Read a consistent batch snapshot and publish immutable report revisions."""

import json
import os
import time
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from .batch_store import SNAPSHOT_TTL, StoreError, cursor_snapshot, page
from .intake import stamp
from .ledger import Ledger, batch_timing, decode, pack
from .output import output_root
from .portable import output_path
from .progress import metrics

FINAL = {"completed", "partial", "failed", "skipped"}
SETTLED = FINAL | {"blocked", "ready"}
NOTICE = "费用为人民币估算，最终以供应商账单为准。"


def aggregate_state(states, has_source_issues=False):
    states = set(states)
    for state in ("running", "verifying", "importing", "queued", "blocked", "ready"):
        if state in states:
            return state
    if states == {"completed"} and not has_source_issues:
        return "completed"
    return "partial" if states & {"completed", "partial"} else "failed"


def _iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def _ms(start, end):
    return round(max(0, end - start) * 1000)


def _timing(task, master, imported, attempts, now, started):
    stop = task["updated"] if task["state"] in FINAL | {"ready"} else now
    sent = [a for a in attempts if a["sent"] is not None]
    first = min((a["sent"] for a in sent), default=None)
    queue = _ms(task["created"], master if master is not None else stop)
    duration = 0
    if master is not None:
        end = imported["updated"] if imported["state"] != "importing" else stop
        duration = _ms(master, end)
        if attempts or task["state"] == "queued":
            queue += _ms(started if started is not None else end, first if first is not None else stop)
    timing = batch_timing(None, first, sent)
    finished = timing["finished"] if timing else None
    return dict(import_ms=duration, queue_ms=queue, started_at=_iso(first), finished_at=_iso(finished),
                execution_ms=_ms(first, finished if finished is not None else stop) if timing else 0,
                elapsed_ms=_ms(task["created"], stop))


def _meter_ref(device, side, key):
    return stamp([device, side, key]) if key else None


def _meter(task, device, side, key, values, *, historical=False, source="mcp", attempt=None):
    # Stable reference without exposing private native job identifiers.
    return dict(task_id=task, device=device, engine=side, source=source, historical=historical,
                meter_ref=_meter_ref(device, side, key), attempt=attempt,
                estimated_cny=values.get("cny", values.get("estimated_cny")),
                calls=values.get("calls"), partial=values.get("partial", True))


def _key(origin, kind):
    if kind == "highlights":
        return "b", origin.get("batch")
    return "a", origin.get("job") or next((f["job"] for f in origin.get("files", [])), None)


def _charges(task, device, attempts, operations):
    for a in attempts:
        # Unsent work and definite pre-admission rejections have no model calls.
        if not a["batch"] and not a["live"] and (
                a["state"] in ("rejected", "cancelled", "waiting", "resource", "delayed", "blocked")):
            continue
        usage = metrics(a)
        unknown = ("attempt", a["id"])
        if a["side"] == "a":
            entries = usage["jobs"] or {unknown: {}}
        else:
            entries = {a["batch"] or unknown: usage}
        for key, value in entries.items():
            row = _meter(task, device, a["side"], key, value, attempt=a["attempt"])
            if a["live"].get("history_pending"):
                row["partial"] = True
            yield row

    for op in operations:
        if op["action"] not in ("reuse", "follow"):
            continue
        origin = op["origin"]
        if op["action"] == "follow" and "historical_cost" not in origin and (
                not op.get("delivery") or not origin.get("batch")):
            continue
        side, key = _key(origin, op["kind"])
        yield _meter(task, origin["device"], side, key or ("operation", op["id"]),
                     origin.get("historical_cost", {}), historical=True, source=origin["source"])


def _deduplicate(rows):
    # Input in observation order. Prefer the latest complete cumulative reading.
    chosen = {}
    for row in rows:
        ref = row["meter_ref"]
        rank = (not row["historical"], not row["partial"], row["estimated_cny"] is not None)
        if ref not in chosen or rank >= chosen[ref][0]:
            chosen[ref] = rank, row
    return [row for _, row in chosen.values()]


def _costs(rows, as_of, historical=False):
    values = [r for r in rows if r["historical"] == historical]
    missing = [r["meter_ref"] for r in values if r["partial"]]
    amounts = [Decimal(r["estimated_cny"]) for r in values if r["estimated_cny"] is not None]
    calls = [r["calls"] for r in values if r["calls"] is not None]
    return dict(estimated_cny=format(sum(amounts, Decimal(0)), "f") if amounts or not values else None,
                calls=sum(calls) if calls or not values else None, partial=bool(missing),
                missing_sources=missing, as_of=as_of)


def _issues(con, task):
    for row in con.execute("""SELECT i.*,o.kind,json_extract(o.payload,'$.index') episode_index
                              FROM mcp_issues i LEFT JOIN mcp_operations o
                              ON i.op_id=o.id WHERE i.task_id=? ORDER BY i.rowid""", (task,)):
        data = json.loads(row["payload"])
        yield dict(issue_id=row["id"], task_id=task, stage=row["kind"], code=row["code"],
                   state=row["state"], revision=row["revision"], actions=data["actions"],
                   operation_id=row["op_id"], episode_index=row["episode_index"],
                   blocked_by=data.get("blocked_by", []),
                   exhausted=data.get("exhausted", row["code"] == "RETRY_EXHAUSTED"),
                   pending=data.get("pending", False), next_at=_iso(data.get("next_at")))


def _delivery(data, operations, outputs, stopped):
    mix = (data["options"] or {}).get("mix", {})
    targets = dict((data["options"] or {}).get("highlights", {}).get("per_variant", {}))
    executable = targets.copy()
    if mix.get("mode", "off") != "off":
        targets["mix"] = mix.get("count")
        executable["mix"] = mix["max_files"]
    files = [r for r in outputs if r["verified"]]
    selected = sum(r["selected"] for r in files)
    counts = Counter(r["variant"] for r in files)
    produced = Counter(r["variant"] for r in outputs if r["reason"] != "PRODUCTION_FAILED")
    variants = {}
    for variant, target in targets.items():
        actual = selected if variant == "mix" and mix["selection_target"] else counts[variant]
        basis = executable[variant] if target is None else target
        variants[variant] = dict(requested=target, executable=executable[variant],
                                 produced=produced[variant], verified=counts[variant],
                                 selected=selected if variant == "mix" else 0,
                                 shortfall_basis="executable" if target is None else "requested",
                                 shortfall=max(0, basis - actual) if stopped else None)
    if mix.get("mode") == "all":
        # A candidate is a production opportunity, never a guaranteed delivery.
        combos = [o for o in operations if o["kind"] == "mix"]
        variants["mix"].update(
            no_suitable_clip=sum(o["reason"] == "NO_SUITABLE_CLIP" for o in combos),
            production_failed=sum(o["reason"] == "PRODUCTION_FAILED" or
                                  (not o["reason"] and o["state"] in ("failed", "cancelled"))
                                  for o in combos))
    reasons = {o["reason"] for o in operations if o["reason"]}
    reasons.update(s["code"] for s in data["skip_reasons"])
    if mix.get("shortfall"):
        reasons.add("INSUFFICIENT_COMBINATIONS")
    if stopped and any(v["shortfall"] for v in variants.values()):
        if mix.get("selection_target") and variants["mix"]["shortfall"]:
            reasons.add("SELECTION_SHORTFALL")
        if any(v["shortfall"] for k, v in variants.items() if k != "mix"):
            reasons.add("HIGHLIGHT_SHORTFALL")
    return dict(variants=variants, verified=len(files), selected=selected, reasons=sorted(reasons),
                reused=sum(r["action"] != "produce" for r in files),
                empty=sum(o["reason"] == "NO_SUITABLE_CLIP" for o in operations))


def _series(con, task, device, now, started):
    ref = task["id"]
    data = json.loads(task["payload"])
    master = con.execute("SELECT created FROM mcp_links WHERE task_id=? AND kind='master'", (ref,)).fetchone()
    attempts = [decode(r) for r in con.execute("""SELECT a.* FROM mcp_links l JOIN attempts a
        ON a.task=l.desk_task WHERE l.task_id=? AND l.kind<>'master'
        ORDER BY coalesce(a.checked,a.finished,a.sent,a.started),a.id""", (ref,))]
    operations, units = [], []
    retries = Counter(dict(transfer=0, service=0, reconcile=0, production=0))
    imported = None
    for op in con.execute("SELECT * FROM mcp_operations WHERE task_id=? ORDER BY rowid", (ref,)):
        value = json.loads(op["payload"])
        if op["kind"] == "import":
            imported = op
        if op["owner_id"] is None:
            retries.update(value.get("retry_used", {}))
        if op["kind"] in ("mix", "highlights"):
            operations.append(dict(value, id=op["id"], kind=op["kind"]))
            delivery = value.get("delivery", {})
            origin = value["origin"]
            meter = _meter_ref(origin.get("device"), *_key(origin, op["kind"]))
            units.append(dict(value["unit"], operation_id=op["id"], action=value["action"], meter_ref=meter,
                              state=op["state"], source=origin.get("source"), device=origin.get("device"),
                              owner_task_id=origin.get("task_id"), verified=delivery.get("verified", 0),
                              produced=delivery.get("produced", 0),
                              reason=delivery.get("reason") or value.get("reason")))
    rows = _deduplicate(_charges(ref, device, attempts, operations))
    outputs = [json.loads(r[0]) for r in con.execute(
        "SELECT payload FROM mcp_outputs WHERE task_id=? ORDER BY rowid", (ref,))]
    files = [{k: o[k] for k in ("output_id", "variant", "first", "last", "rank", "path",
                                 "selected", "action", "source", "device")} for o in outputs if o["verified"]]
    options = data["options"]
    if options:
        options["mix"].pop("windows", None)
    issues = list(_issues(con, ref))
    failure = {i["stage"] for i in issues if i["stage"] and i["state"] == "open"}
    failure.update(u["kind"] for u in units if u["state"] in ("failed", "partial", "skipped"))
    failure.update(item["branch"] for item in data["skip_reasons"])
    actions = sorted({a for i in issues if i["state"] == "open" for a in i["actions"]})
    as_of = _iso(now)
    summary = dict(task_id=ref, series_id=task["series_id"], state=task["state"], title=data["title"],
                   episode_count=len(data["episodes"]), options=options, retries=dict(retries),
                   timing=_timing(task, master[0] if master else None, imported, attempts, now, started),
                   costs=_costs(rows, as_of), historical_costs=_costs(rows, as_of, True),
                   failed_stages=sorted(failure), actions=actions, operations=units, files=files,
                   **_delivery(data, units, outputs, task["state"] in FINAL))
    return summary, rows, issues


def _snapshot(con, scope, now):
    task = scope.get("task_id")
    batch = con.execute("""SELECT * FROM mcp_batches WHERE id=coalesce(?,
        (SELECT batch_id FROM mcp_tasks WHERE id=?))""", (scope.get("batch_id"), task)).fetchone()
    if not batch:
        raise StoreError("NOT_FOUND")
    ref = batch["id"]
    config = json.loads(batch["payload"])
    saved = con.execute("SELECT created,payload FROM mcp_reports WHERE batch_id=? AND revision=?",
                        (ref, batch["revision"])).fetchone()
    if saved and not task:
        return json.loads(saved["payload"])
    paths = []
    if saved:
        now = saved["created"]
        paths = json.loads(saved["payload"])["paths"]
    tasks = con.execute("""SELECT * FROM mcp_tasks WHERE batch_id=? AND (? IS NULL OR id=?)
                           ORDER BY rowid""", (ref, task, task)).fetchall()
    started = con.execute("SELECT created FROM mcp_requests WHERE batch_id=? AND name='start_series'",
                          (ref,)).fetchone()
    series, meters = [], []
    issues = [] if task else config["issues"].copy()
    states = Counter(t["state"] for t in tasks)
    state = tasks[0]["state"] if task else aggregate_state(states, bool(issues))
    final = state in FINAL or state == "ready"
    stop = max(t["updated"] for t in tasks) if final else now
    for t in tasks:
        row, sources, problems = _series(con, t, config["device"], now, started[0] if started else None)
        series.append(row)
        meters.extend(sources)
        issues.extend(problems)
    meters = _deduplicate(meters)
    summary = dict(batch_id=ref, device=config["device"], state=state, started_at=_iso(batch["created"]),
                   finished_at=_iso(stop) if final else None, as_of=_iso(now),
                   elapsed_ms=_ms(batch["created"], stop), total=len(tasks), issue_count=len(issues),
                   **{s: states[s] for s in sorted(SETTLED)},
                   **{k: sum(t[k] for t in series) for k in ("verified", "selected", "reused", "empty")})
    report = dict(batch_id=ref, revision=batch["revision"], state=state, settled=state in SETTLED,
                  final=final, summary=summary, series=series, issues=issues, paths=paths,
                  costs=_costs(meters, _iso(now)), historical_costs=_costs(meters, _iso(now), True),
                  meters=meters, notice=NOTICE)
    report["narrative"] = _narrative(report)
    return report


def summarize(db: Ledger, scope: dict, now: float, *, con=None) -> dict:
    if set(scope) not in ({"batch_id"}, {"task_id"}):
        raise ValueError("invalid scope")
    if con is not None:
        data = _snapshot(con, scope, now)
    else:
        with db.tx(False) as reader:
            data = _snapshot(reader, scope, now)
    data["paths"] = [str(output_path(db.root, p)) for p in data["paths"]]
    for series in data["series"]:
        for item in series["files"]:
            item["path"] = str(output_path(db.root, item["path"]))
    return data


def _amount(costs):
    if costs["estimated_cny"] is None:
        return "计量缺失"
    return ("仅已知费用 " if costs["partial"] else "") + costs["estimated_cny"] + " 元"


def _narrative(report):
    s = report["summary"]
    lines = [
        f"共 {s['total']} 剧，完成 {s['completed']}，部分完成 {s['partial']}，失败 {s['failed']}，"
        f"跳过 {s['skipped']}，阻塞 {s['blocked']}。",
        f"核验交付 {s['verified']} 条，其中复用 {s['reused']} 条，精选 {s['selected']} 条。",
        f"本次新增 {_amount(report['costs'])}，复用历史 {_amount(report['historical_costs'])}。",
        NOTICE,
    ]
    full = [r["variants"]["mix"] for r in report["series"]
            if r["variants"].get("mix", {}).get("shortfall_basis") == "executable"]
    if full:
        lines.append(f"全量混剪不保证每个组合都能出片。无合适片段 {sum(v['no_suitable_clip'] for v in full)} 个，"
                     f"制作失败 {sum(v['production_failed'] for v in full)} 个。")
    if not report["final"]:
        lines.append("尚未最终结算。")
    if any(i["code"] == "SUBMISSION_UNKNOWN" and i.get("state") == "open" for i in report["issues"]):
        lines.append("未知回执保留占用，只能核实原操作。")
    if any("HISTORY_CONFLICT" in row["reasons"] for row in report["series"]):
        lines.append("存在历史冲突，相关制作已跳过。")
    if any(i["code"] == "SUBMISSION_REJECTED" and i.get("state") == "open" for i in report["issues"]):
        lines.append("存在提交被拒的操作，请先核对原批次。")
    return "".join(lines)


def _text(report):
    s = report["summary"]
    lines = [
        f"批次 {s['batch_id']}  第 {report['revision']} 版  {s['device'].upper()}  {s['state']}",
        f"受理于 {s['started_at']}，统计截至 {s['as_of']}，总用时 {s['elapsed_ms']} 毫秒。",
        report["narrative"],
    ]
    for row in report["series"]:
        timing = row["timing"]
        lines.extend(["", f"{row['title']}（{row['episode_count']} 集） {row['state']}",
                      f"导入 {timing['import_ms']} 毫秒，排队 {timing['queue_ms']} 毫秒，"
                      f"执行 {timing['execution_ms']} 毫秒，重试 {sum(row['retries'].values())} 次。",
                      f"本次新增 {_amount(row['costs'])}，复用 {row['reused']} 条。"])
        for key, v in row["variants"].items():
            shortage = v["shortfall"] if v["shortfall"] is not None else "待核验"
            if v["shortfall_basis"] == "executable":
                gap = "差额待核验" if v["shortfall"] is None else f"与可执行组合数相差 {shortage} 个"
                lines.append(f"全量混剪可执行 {v['executable']} 个组合，交付 {v['verified']} 条，{gap}。"
                             f"无合适片段 {v['no_suitable_clip']} 个，制作失败 {v['production_failed']} 个。")
            else:
                lines.append(f"{key}  目标 {v['requested']}，可执行 {v['executable']}，"
                             f"交付 {v['verified']}，缺口 {shortage}。")
        lines.extend(row["reasons"])
        lines.extend(("精选 " if f["selected"] else "") + f["path"] for f in row["files"])
    for issue in report["issues"]:
        lines.append(" ".join((issue.get("task_id", ""), issue["code"], issue.get("state", ""),
                               *issue.get("actions", []))))
    return "\n".join(lines) + "\n"


def _write(path, content):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def publish_report(db: Ledger, batch_id: str, now: float) -> dict:
    """Commit the stopped state and publication receipt together, before hold release."""
    now = datetime.fromtimestamp(now, timezone.utc).timestamp()
    with db.locks["mcp-report-" + batch_id]:
        with db.tx(False) as con:
            data = _snapshot(con, dict(batch_id=batch_id), now)
            if not data["settled"]:
                raise StoreError("REVISION_CONFLICT")
            if data["paths"]:
                return data
            previous = con.execute("SELECT state FROM mcp_batches WHERE id=?", (batch_id,)).fetchone()[0]
        revision = data["revision"]
        # Publication changes the public view from verifying to settled,
        # even when import already persisted ready. Existing receipts returned above.
        data["revision"] += 1
        root = output_root(db.root) / "reports" / batch_id
        dest = root / str(data["revision"])
        if dest.resolve() != dest:
            raise StoreError("ACCESS_DENIED")
        root.mkdir(parents=True, exist_ok=True)
        paths = [dest / "report.json", dest / "summary.txt"]
        data["paths"] = list(map(str, paths))
        # A crash between the directory rename and SQLite commit leaves a complete pair.
        # Recreate it from trusted ledger data at the original cutoff before adoption.
        existing = dest.exists()
        if existing:
            if any(p.resolve() != p or not p.is_file() for p in paths):
                raise StoreError("ACCESS_DENIED")
            cutoff = json.loads(paths[0].read_text("utf-8"))["summary"]["as_of"]
            now = datetime.fromisoformat(cutoff).timestamp()
            original = summarize(db, dict(batch_id=batch_id), now)
            original.update(paths=data["paths"], revision=data["revision"])
            data = original
        content = [pack(data), _text(data)]
        with TemporaryDirectory(dir=root, prefix=".pending-") as staging:
            for path, text in zip(paths, content):
                if existing:
                    if path.read_bytes() != text.encode("utf-8"):
                        raise StoreError("ACCESS_DENIED")
                else:
                    _write(Path(staging) / path.name, text)
            with db.tx() as con:
                if not con.execute("""UPDATE mcp_batches SET state=?,revision=?,updated=?
                    WHERE id=? AND revision=? AND state=?""",
                                   (data["state"], data["revision"], now,
                                    batch_id, revision, previous)).rowcount:
                    raise StoreError("REVISION_CONFLICT")
                if not existing:
                    Path(staging).rename(dest)
                con.execute("INSERT INTO mcp_reports VALUES(?,?,?,?)",
                            (batch_id, data["revision"], now, content[0]))
        return data


def get_report(db: Ledger, args: dict) -> dict:
    """Read-only pagination. Freeze the cutoff and invalidate on observable changes."""
    now = time.time()
    cursor = args.get("cursor")
    ref = cursor_snapshot(cursor) if cursor else str(round(now * 1000))
    if not ref.isascii() or not ref.isdigit() or not 0 <= round(now * 1000) - int(ref) < SNAPSHOT_TTL * 1000:
        raise StoreError("CURSOR_EXPIRED")
    report = summarize(db, args["scope"], int(ref) / 1000)
    detail = args.get("detail", "summary")
    options = dict(args, detail=detail, tool="get_report", revision=report["revision"],
                   published=bool(report["paths"]))
    rows = dict(summary=report["issues"], series=report["series"], costs=report["meters"])[detail]
    if detail == "series":
        rows = [dict({k: v for k, v in row.items() if k not in ("files", "operations")},
                     by_action=dict(Counter(u["action"] for u in row["operations"]))) for row in rows]
    public = {k: v for k, v in report.items() if k not in ("issues", "series", "meters")}
    return dict(public, **page(rows, options, ref, db=db))
