"""Explicit, closed native contracts. No implicit downgrade, claim, or submission retries."""

import json
import re
from pathlib import Path

from .intake import Gate, count, meta, valid

VARIANTS = {"highlight", "prefixed"}
MODES = {"sequential", "staggered", "together", "relay"}
TERMINAL = {
    "a": {"partial", "succeeded", "failed"},
    "b": {"partial", "completed", "failed"},
}
A_RESULTS = {"succeeded", "no_suitable_clip", "processing_failed", "rejected_input"}
GROUPS = {
    "enhanced": "增强剧情剪辑",
    "highlight": "独立高光",
    "prefixed": "高光＋完整起始集",
}


def clean(text):
    if not text:
        return ""
    s = str(text)
    if re.search(r"(?i)(bearer\s+|sk-[\w-]{6}|api[_-]?key|token=)", s):
        return "错误详情含敏感字段，请查专用服务"
    return re.sub(r"(?i)(?:https?://|[a-z]:[\\/]|\\\\|(?<!\w)/)[^\s]+", "…", s)[:500]


def identifier(s):
    if not isinstance(s, str) or not re.fullmatch("[0-9a-zA-Z_-]{1,96}", s):
        raise Gate("无效的原生任务标识")
    return s


def options(plan, a, b, target, variants, mode="sequential", allowed=()):
    if type(a) is not bool or type(b) is not bool or not (a or b):
        raise Gate("至少选择一侧")
    if a and (errors := valid(plan)):
        raise Gate("，".join(errors))
    if b and (
        type(target) is not int
        or not 0 < target < 2**53
        or not variants
        or not set(variants) <= VARIANTS
        or len(set(variants)) != len(variants)
    ):
        raise Gate("请选择有效的高光数量和版本")
    if mode not in MODES or mode not in {"sequential", *allowed}:
        raise Gate("该同机配置未通过准入")
    if not (a and b) and mode != "sequential":
        raise Gate("并行需要同时选择混剪和高光")
    if mode == "relay" and set(variants) != VARIANTS:
        raise Gate("多剧错峰接力需要同时选择独立高光和高光接原片")
    total = count(len(plan["episodes"])) if a else 0
    if combo := plan.get("combo"):
        check(a and not b and not plan.get("focus") and mode == "sequential"
              and 2 <= len(plan["episodes"]) <= 4
              and combo["first"] == plan["first"]
              and combo["last"] == plan["first"] + len(plan["episodes"]) - 1)
        total = 1
    if f := plan.get("focus"):
        check(mode == "sequential" and target == 1 and a == (f["side"] == "a")
              and b == (f["side"] == "b") and variants == ([] if a else [f["variant"]]))
        if a:
            check(2 <= len(plan["episodes"]) <= 4 and f["variant"] == "enhanced"
                  and f["label"] == f"{plan['first']}–{plan['episodes'][-1]['episode_index']}")
            total = 1
    return {
        "sides": [s for s, v in (("a", a), ("b", b)) if v],
        "mode": mode,
        "variants": sorted(variants) if b else [],
        "target": target if b else 0,
        "total": total,
        "max_files": total + (target * len(variants) if b else 0),
    }


def fields(side, plan, choice, force):
    args = {"force": "true" if force else "false"}
    if side == "a":
        return dict(
            args,
            metadata=json.dumps(meta(plan)),
            editing_strategy="enhanced",
            strategy_version="enhanced-1",
        )
    return dict(
        args,
        highlight_count=str(choice["target"]),
        variants=choice["variants"],
        first_index=str(plan["first"]),
    )


def eligible(mode, a, now, timeout=900):
    # Only the isolated legacy experiment permits a timer to release B.
    if mode in ("staggered", "relay") and timeout is None and a:
        return a["state"] in {"done", "rejected", "cancelled", "blocked"} or (
            a["state"] in {"active", "paused"} and bool(a.get("live", {}).get("ready"))
        )
    if not a or a["state"] in (
        "done",
        "blocked",
        "resource",
        "paused",
        "rejected",
        "cancelled",
    ):
        return True
    if a["state"] in ("unknown", "isolated"):
        return False
    if mode == "together":
        return True
    return mode == "staggered" and bool(
        a.get("live", {}).get("ready") or now - a["started"] >= timeout
    )


def check(ok):
    if not ok:
        raise Gate("原批次身份、顺序或配置不一致，已隔离该侧")


def numbers(value):
    if isinstance(value, dict):
        return {
            k: numbers(v)
            for k, v in value.items()
            if re.fullmatch(r"[\w. /-]{1,80}", k)
        }
    if isinstance(value, list):
        return [numbers(v) for v in value]
    if isinstance(value, (int, float)) or value is None:
        return value
    return clean(value)


def normalize(side, batch, raw, plan, choice):
    first = plan["first"]
    n = len(plan["episodes"])
    items = []
    info = {}
    errors = empty = closed = ready = 0
    if side == "a":
        total = choice["total"]
        check(
            raw["batch_id"] == batch
            and raw["pipeline"] == "enhanced-1"
            and raw["editing_strategy"] == "enhanced"
            and raw["first_episode"] == first
            and raw["last_episode"] == first + n - 1
            and raw["total"] == total == len(raw["jobs"])
        )
        state = raw["status"]
        spans = {
            (i, i + w - 1) for w in (2, 3, 4) for i in range(first, first + n - w + 1)
        }
        if plan.get("focus") or plan.get("combo"):
            spans = {(first, first + n - 1)}
        jobs = set()
        for j in raw["jobs"]:
            job = identifier(j["job_id"])
            span = (j["first_episode"], j["last_episode"])
            check(
                span in spans
                and job not in jobs
                and j.get("pipeline", "enhanced-1") == "enhanced-1"
            )
            jobs.add(job)
            spans.remove(span)
            status = j["status"]
            check(status in A_RESULTS | {"queued", "running", "paused"})
            closed += status in A_RESULTS
            empty += status == "no_suitable_clip"
            path = j.get("download_url") if status == "succeeded" else None
            if path:
                check(path == f"/jobs/{job}/artifacts/clip.mp4")
            errors += int(
                status in ("rejected_input", "processing_failed")
                or (status == "succeeded" and not path)
            )
            ready += bool(path)
            enhancement = j.get("enhancement") or {}
            items.append(
                {
                    "job": job,
                    "label": f"{span[0]}–{span[1]}",
                    "variant": "enhanced",
                    "status": status,
                    "stage": clean(j.get("current_stage")),
                    "outcome": clean(enhancement.get("outcome")) or "未知",
                    "reason": clean(
                        enhancement.get("fallback_reason") or j.get("reason")
                    ),
                    "selection": clean(enhancement.get("reason")),
                    "used_count": enhancement.get("delivered_episode_count"),
                    "duration_ms": j.get("actual_duration_ms"),
                    "path": path,
                }
            )
        info.update(total=total, closed=closed, expected=total)
        if state in TERMINAL[side]:
            check(closed == total)
    else:
        state = raw["state"]
        job = identifier(raw["job_id"])
        variants = choice["variants"]
        check(
            raw["id"] == batch
            and raw["first_index"] == first
            and raw["sources"] == [e["name"] for e in plan["episodes"]]
            and raw["highlight_count"] == choice["target"]
            and sorted(raw["variants"]) == variants
        )
        selected = len(raw["highlights"])
        check(selected <= choice["target"])
        for rank, entry in enumerate(raw["highlights"], 1):
            check(entry["rank"] == rank and sorted(entry["outputs"]) == variants)
            review = entry.get("review")
            if isinstance(review, dict):
                review = review.get("comment")
            for v in variants:
                o = entry["outputs"][v]
                path = o.get("download_path") if o["state"] == "ready" else None
                if path:
                    check(path == f"/episodes/{job}/outputs/{rank}/{v}")
                ready += bool(path)
                errors += int(
                    o["state"] == "failed" or (o["state"] == "ready" and not path)
                )
                name = o.get("filename")
                if name:
                    check(Path(name).name == name)
                items.append(
                    {
                        "job": job,
                        "label": str(rank),
                        "title": clean(entry.get("title")),
                        "review": clean(
                            entry.get("review_note") or entry.get("warning") or review
                        ),
                        "variant": v,
                        "status": o["state"],
                        "path": path,
                        "filename": name,
                        "reason": clean(o.get("error")),
                    }
                )
        issues = [clean(x) for x in raw.get("issues", [])]
        errors += len(issues)
        if state == "failed" and (raw.get("error") or raw.get("retryable")):
            errors += 1
        if not selected and state in TERMINAL[side] and not errors:
            empty = 1
        info.update(
            job=job,
            target=choice["target"],
            selected=selected,
            expected=selected * len(variants),
            issues=issues,
            stage=clean(raw.get("stage")),
            reason=clean(raw.get("error")),
            retryable=raw.get("retryable") is True,
            cleanup=raw.get("cleanup_status"),
            timings=numbers(raw.get("timings", {})),
        )
    check(
        state
        in TERMINAL[side]
        | ({"queued", "running", "paused"} if side == "a" else {"queued", "running"})
    )
    return dict(
        info,
        native=state,
        items=items,
        errors=errors,
        empty=empty,
        ready=ready,
        partial=state == "partial"
        or bool(errors)
        or ready < info["expected"]
        or (side == "b" and info["selected"] < choice["target"]),
    )


def version(item):
    if item["variant"] == "enhanced":
        return item.get("outcome") or "未知"
    return item["variant"]


def display_status(status, attempts):
    """Clarify the result without changing audit or scheduler state."""
    if status != "部分交付" or any(a["state"] != "done" for a in attempts):
        return status
    for a in attempts:
        if a["live"].get("native") == "failed":
            return "部分交付（高光失败）" if a["side"] == "b" else "部分交付（混剪失败）"
    for a in attempts:
        live = a["live"]
        if not live.get("ready") or live["ready"] != live.get("expected"):
            return status
        if a["side"] == "b" and (not live.get("target") or live.get("selected") != live["target"]):
            return status
    return "已交足，有告警"


def outcome(attempts):
    states = {a["state"] for a in attempts}
    if not states:
        return "待确认"
    if states & {"active", "sending", "waiting", "resource", "delayed"}:
        return "进行中"
    if states & {"paused", "unknown", "isolated", "blocked"}:
        return "待处理"
    results = [a.get("live", {}) for a in attempts]
    if not any(r.get("ready") for r in results):
        # The first successful publication is retained when a later check finds nothing.
        if states == {"done"} and any(a.get("first") is not None for a in attempts):
            return "成片缺失"
        if "rejected" in states or any(r.get("errors") for r in results):
            return "失败"
        return "无合适成片" if all(r.get("empty") for r in results) else "待核实"
    return (
        "部分交付"
        if states != {"done"} or any(r.get("partial", True) for r in results)
        else "全部交付"
    )
