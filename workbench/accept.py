"""Exercise the local console via its HTTP API. Explicit paid step and query-only resumption."""

import argparse
import json
import re
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx

from .contracts import identifier
from .intake import Gate, checksum, count, stamp
from .native import RUN


def summarize(row):
    runs = {a["side"]: a for a in row["latest"]}
    a, b = (runs.get(s, {}).get("live", {}) for s in ("a", "b"))
    hist = a.get("history", {})
    usage = [v.get("usage") or {} for v in hist.values()]
    btime = b.get("timings", {})
    report = {
        "id": row["id"],
        "status": row["status"],
        "episodes": len(row["plan"]["episodes"]),
        "fingerprint": row["plan"]["fingerprint"],
        "source_bytes": row["plan"]["bytes"],
        "a": {
            "jobs": a.get("total"),
            "files": a.get("ready"),
            "history": len(hist),
            "states": dict(Counter(j["status"] for j in a.get("items", []))),
            "outcomes": dict(
                Counter(
                    j["outcome"]
                    for j in a.get("items", [])
                    if j["status"] == "succeeded"
                )
            ),
            "calls": sum(x.get("api_calls", 0) for x in usage),
            "unpriced": sum(x.get("unpriced_calls", 0) for x in usage),
            "estimated_cny": str(
                sum(
                    Decimal(x["estimated_cost_cny"])
                    for x in usage
                    if x.get("estimated_cost_cny")
                )
            )
            if hist
            else None,
        },
        "b": {
            "selected": b.get("selected"),
            "issues": len(b.get("issues", [])),
            "files": b.get("ready"),
            "cost": btime.get("model_cost"),
            "usage": btime.get("model_usage"),
        },
        "timing": {
            s: {
                name: round(v[name] - row["submitted"], 3) if v[name] else None
                for name in ("sent", "accepted", "first", "finished")
            }
            for s, v in runs.items()
        },
    }
    for side in {"a", "b"} - runs.keys():
        del report[side]
    return report


def preview(c, source, title):
    files = sorted(
        (
            p
            for p in source.iterdir()
            if p.suffix.lower() in (".mov", ".mp4") and p.is_file()
        ),
        key=lambda p: p.name,
    )
    names = {p.name: p for p in files}
    if len(names) < 2:
        raise Gate("需要至少两集")
    r = (
        c.post("/api/new", json={"title": title, "first": 1, "names": list(names)})
        .raise_for_status()
        .json()
    )
    key = identifier(r["id"])
    print("Intake", key, flush=True)
    for i, ep in enumerate(r["plan"]["episodes"], 1):
        path = names[ep["name"]]
        with path.open("rb") as f:
            v = (
                c.put(
                    f"/api/{key}/episode/{i}",
                    content=f,
                    headers={"Content-Length": str(path.stat().st_size)},
                )
                .raise_for_status()
                .json()
            )
        if checksum(path) != v.get("original_sha256", v["sha256"]):
            raise Gate("接收摘要不一致")
    row = c.post(f"/api/{key}/seal").raise_for_status().json()
    plan = row["plan"]
    if (
        row["issues"]
        or row["attempts"]
        or plan["fingerprint"] != stamp(plan["episodes"])
    ):
        raise Gate("母本未通过预检")
    print(
        "Preview",
        key,
        len(files),
        count(len(files)),
        plan["bytes"],
        plan["fingerprint"],
        plan["warnings"],
        flush=True,
    )
    return key


def watch(c, key):
    last = None
    delay = 3
    while True:
        try:
            r = c.get("/api/task/" + key, timeout=30).raise_for_status().json()
        except httpx.TransportError as exc:
            print("Poll only", type(exc).__name__, delay, flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        delay = 3
        info = [
            (
                a["side"],
                a["state"],
                a["live"].get("stage"),
                a["live"].get("closed"),
                a["live"].get("ready"),
                a["why"],
            )
            for a in r["latest"]
        ]
        if info != last:
            print(time.strftime("%H:%M:%S"), info, flush=True)
            last = info
        if not r["latest"] or any(
            a["state"] in ("unknown", "isolated", "paused") for a in r["latest"]
        ):
            raise Gate("需要核查原批次")
        if all(a["state"] in ("done", "rejected") for a in r["latest"]):
            return r
        time.sleep(3)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--port", type=int, default=8100)
    action = cli.add_mutually_exclusive_group(required=True)
    action.add_argument("--preview", type=Path)
    action.add_argument("--submit")
    action.add_argument("--watch")
    cli.add_argument("--title", default="新剧")
    cli.add_argument("--name", default="v1")
    cli.add_argument("--paid", action="store_true")
    cli.add_argument("--side", choices=("a", "b", "both"), default="both")
    cli.add_argument("--target", type=int, default=1)
    cli.add_argument(
        "--mode", choices=("sequential", "staggered", "together"), default="sequential"
    )
    args = cli.parse_args()
    if not re.fullmatch("[a-zA-Z0-9]+", args.name):
        cli.error("Invalid deployment")
    home = RUN / ("desk-" + args.name)
    with httpx.Client(
        base_url=f"http://127.0.0.1:{args.port}",
        headers={"x-workbench": "1"},
        trust_env=False,
        limits=httpx.Limits(keepalive_expiry=2),
        timeout=600,
    ) as c:
        health = c.get("/api/services").raise_for_status().json()
        if not all(health["online"].values()) or health["bindings"] != json.loads(
            (home / "bindings.json").read_text()
        ):
            raise Gate("专用实例不可用")
        if args.preview:
            preview(c, args.preview, args.title)
            return
        key = identifier(args.submit or args.watch)
        if args.submit:
            if not args.paid:
                cli.error("Explicit --paid required for live production")
            row = c.get("/api/task/" + key).raise_for_status().json()
            if not row["sealed"] or (row["issues"] and args.side != "b"):
                raise Gate("母本不可用")
            if row["attempts"]:
                raise Gate("已有尝试，只能使用 --watch 查询")
            payload = {
                "a": args.side != "b",
                "b": args.side != "a",
                "target": args.target,
                "mode": args.mode,
                "variants": ["highlight", "prefixed"],
                "paid": True,
                "fingerprint": row["plan"]["fingerprint"],
            }
            c.post(f"/api/{key}/confirm", json=payload).raise_for_status()
        row = watch(c, key)
        data = summarize(row)
        receipt = c.post(f"/api/{key}/export").raise_for_status().json()
        data["export"] = receipt
        with (home / ("accept-" + uuid4().hex[:10] + ".json")).open(
            "x", encoding="utf8"
        ) as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(json.dumps(data, ensure_ascii=False), flush=True)
        if (
            row["status"] != "全部交付"
            or receipt["files"] != row["choice"]["max_files"]
            or receipt["missing"]
        ):
            raise Gate("存在未交付项，请检查原生结果及已就绪文件")


if __name__ == "__main__":
    main()
