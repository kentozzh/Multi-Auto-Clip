"""Read-only progress and published model charges. Never infer a price from tokens."""

from decimal import Decimal, InvalidOperation
from math import isfinite
from statistics import median


def queue_forecast(ledger, task):
    """Single-A FIFO only. Exclude time spent waiting for admission from history."""
    with ledger.tx(False) as db:
        pending = db.execute("""
            SELECT a.task,a.side,a.state,a.binding,a.accepted,a.checked,a.why,
                   json_extract(a.live,'$.closed') closed,json_extract(s.choice,'$.total') total
            FROM attempts a JOIN series s ON s.id=a.task
            WHERE a.state NOT IN ('done','rejected','cancelled')
              AND a.attempt=(SELECT max(attempt) FROM attempts WHERE task=a.task AND side=a.side)
            ORDER BY a.state='active' DESC,s.created,s.rowid
        """).fetchall()
        target = next((a for a in pending if a["task"] == task), None)
        if not target or target["state"] not in ("waiting", "delayed"):
            return None
        samples = db.execute("""
            SELECT (a.finished-a.sent)*1.0/json_extract(s.choice,'$.total')
            FROM attempts a JOIN series s ON s.id=a.task
            WHERE a.side='a' AND a.binding=? AND a.state='done' AND a.finished>a.sent
              AND json_array_length(s.choice,'$.sides')=1 AND json_extract(s.choice,'$.total')>=2
              AND json_extract(a.live,'$.ready')=json_extract(s.choice,'$.total')
            ORDER BY a.finished DESC LIMIT 10
        """, (target["binding"],)).fetchall()
    if not samples:
        return None
    typical = median(row[0] for row in samples)
    wait = 0
    for pos, row in enumerate(pending):
        if row["side"] != "a" or row["binding"] != target["binding"]:
            return None
        total = count(row["total"])
        if not total:
            return None
        if row["task"] == task:
            return dict(ahead=pos, start_in=round(wait), finish_in=round(wait + typical * total))
        if row["state"] == "active" and not row["why"]:
            closed = count(row["closed"]) or 0
            start, end = row["accepted"], row["checked"]
            rate = (end - start) / closed if start and end and end > start and closed >= 2 else typical
            wait += rate * max(0, total - closed)
        elif row["state"] in ("waiting", "delayed"):
            wait += typical * total
        else:
            return None


def money(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and amount >= 0 and abs(amount.as_tuple().exponent) <= 24:
            return format(amount, "f")
    except InvalidOperation:
        pass
    return None


def count(value):
    return value if type(value) is int and value >= 0 else None


def totals(rows):
    prices = [Decimal(r["cny"]) for r in rows if r["cny"] is not None]
    calls = [r["calls"] for r in rows if r["calls"] is not None]
    return {
        "cny": format(sum(prices), "f") if prices else None,
        "calls": sum(calls) if calls else None,
        "partial": not rows or any(r["partial"] for r in rows),
    }


def stage_times(side, live):
    """Only reported measurements. Concurrent job times may overlap."""
    if side == "b":
        timing = live.get("timings") or {}
        stages = {}
        for name in ("analysis", "selection", "publish"):
            seconds = timing.get(name + "_wall_seconds")
            if type(seconds) in (int, float) and 0 <= seconds < 1e9 and isfinite(seconds):
                stages[name] = {"ms": round(seconds * 1000)}
        hits, windows = count(timing.get("cached_windows")), count(timing.get("window_count"))
        if "analysis" in stages and windows and hits is not None and hits <= windows:
            stages["analysis"].update(hits=hits, measured=windows)
        return stages

    stages = {}
    for record in (live.get("history") or {}).values():
        for sample in record.get("stages") or ():
            if not isinstance(sample, dict) or not isinstance(sample.get("stage"), str):
                continue
            elapsed = count(sample.get("elapsed_ms"))
            if elapsed is None:
                continue
            totals = stages.setdefault(sample["stage"], dict(ms=0, measured=0, hits=0))
            totals["ms"] += elapsed
            if isinstance(sample.get("cache_hit"), bool):
                totals["measured"] += 1
                totals["hits"] += int(sample["cache_hit"])
    return stages


def metrics(attempt):
    live = attempt["live"]
    jobs = {}
    remaining = None
    if attempt["side"] == "a":
        history = live.get("history", {})
        for item in live.get("items", []):
            job = item["job"]
            usage = history.get(job, {}).get("usage") or {}
            calls = count(usage.get("api_calls"))
            cost = money(usage.get("estimated_cost_cny"))
            jobs[job] = {
                "cny": cost, "calls": calls,
                "partial": cost is None or calls is None or usage.get("unpriced_calls") != 0,
            }
        result = totals(list(jobs.values()))
        result["partial"] |= bool(live.get("history_pending"))
        closed, total = live.get("closed", 0), live.get("total", 0)
        start, end = attempt.get("accepted"), attempt.get("checked")
        if (attempt["state"] == "active" and 2 <= closed < total and start
                and end and end > start and not attempt.get("why")):
            remaining = round((end - start) * (total - closed) / closed)
    else:
        timing = live.get("timings") or {}
        cost = timing.get("model_cost") or {}
        calls = count(cost.get("requests"))
        if calls is None:
            usage = timing.get("model_usage") or {}
            counts = [count(v.get("requests")) for v in usage.values() if isinstance(v, dict)]
            if counts and None not in counts:
                calls = sum(counts)
        amount = money(cost.get("estimated_cny"))
        result = {
            "cny": amount, "calls": calls,
            "partial": amount is None or calls is None or count(cost.get("metered_requests")) != calls,
        }
    return dict(result, jobs=jobs, remaining=remaining, stages=stage_times(attempt["side"], live))


def dashboard(row, compact=False):
    from .contracts import display_status
    row["display_status"] = display_status(row["status"], row["latest"])
    for attempt in row["attempts"]:
        attempt["metrics"] = metrics(attempt)
        if compact:
            attempt["live"].pop("history", None)
    row["summary"] = totals([a["metrics"] for a in row["latest"]])
    if compact:
        row["latest"] = [
            {k: a[k] for k in ("id", "state", "side")} for a in row["latest"]
        ]
    return row
