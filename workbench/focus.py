"""One selected edit per child. Never send a full native batch for these plans."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from .contracts import A_RESULTS, GROUPS, VARIANTS, check, identifier
from .intake import Gate, checksum, stamp
from .selection import b_record
from .output import local_path


def decision(home, f, episodes):
    try:
        layout, context, winners, _ = b_record(home, f["batch"], f["job"])
        rank = int(f["label"])
        check(1 <= rank <= len(winners) and f["variant"] in VARIANTS
              and len(episodes) == len(layout["ends"]) and context["editor"] in (3, 4, 5, 6))
        return layout, context, winners[rank - 1]
    except (sqlite3.Error, KeyError, ValueError, TypeError, IndexError) as exc:
        raise Gate("原高光剪口缺失或无法核验，已停止重做") from exc


def prepare(c, row, a, index, identity):
    plan = row["plan"]
    side = a["side"]
    items = a["live"].get("items", [])
    if (not c.library or plan.get("focus") or a["state"] != "done"
            or a["binding"] != c.bindings[side] or not 0 <= index < len(items)):
        raise Gate("请选择原任务中已结束的制作记录")
    item = items[index]
    check(identity == {k:item[k] for k in ("job", "label", "variant")})
    f = dict(identity, side=side, parent=row["id"], binding=a["binding"],
             attempt=a["id"], batch=identifier(a["batch"]))
    first = plan["first"]
    last = first + len(plan["episodes"]) - 1
    if side == "a":
        first, last = map(int, item["label"].split("–"))
        check(2 <= last-first+1 <= 4 and item["variant"] == "enhanced")
    else:
        # Recheck the original names, hashes, versions and engine config.
        state, live = c.inspect(row, a, f["batch"])
        check(state == "done" and live["job"] == f["job"]
              and any(all(x[k] == v for k,v in identity.items()) for x in live["items"]))
        f["proof"] = stamp(decision(c.db.root, f, plan["episodes"]))
    suffix = f" · 重做 {GROUPS[f['variant']]} {f['label']}"
    title = plan["title"][:200-len(suffix)] + suffix
    return c.library.reuse(row["id"], first, last, title, focus=f)


def single_job(raw, job, plan, bundle_hash):
    check(raw["job_id"] == job and raw["batch_id"] is None and raw["bundle_hash"] == bundle_hash)
    ends = dict(first_episode=plan["first"], last_episode=plan["episodes"][-1]["episode_index"])
    if combo := plan.get("combo"):
        check(bundle_hash == combo["bundle_hash"]
              and all(raw.get(k, value) == value for k, value in ends.items()))
    path = f"/jobs/{job}/artifacts/clip.mp4" if "clip.mp4" in raw["artifacts"] else None
    state = raw["status"]
    if state in A_RESULTS:
        state = "succeeded" if state in ("succeeded", "no_suitable_clip") else "failed"
    return dict(batch_id=job, total=1, status=state, **ends,
                pipeline=raw["pipeline"], editing_strategy=raw["editing_strategy"],
                jobs=[dict(raw, **ends, download_url=path)])


def render(db, row):
    from .native import ROOT, RUN

    plan = row["plan"]
    f = plan["focus"]
    edit = decision(db.root, f, plan["episodes"])
    check(f["proof"] == stamp(edit))
    job = uuid4().hex
    path = local_path(db.root, job, row["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(home=str(db.root), key=row["id"], job=job, edit=edit, variant=f["variant"],
                   indices=[e["episode_index"] for e in plan["episodes"]])
    env = os.environ.copy()
    env.pop("DASHSCOPE_API_KEY", None)
    subprocess.run(
        [RUN / "python-b/Scripts/python.exe", "-EB", "-X", "utf8", "-m", __package__ + ".focus"],
        input=json.dumps(payload).encode(), cwd=ROOT, env=env, timeout=1800, check=True,
        capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    item = dict(job=job, label=f["label"], variant=f["variant"], status="ready",
                path=f"/local/{job}/clip.mp4", local_sha256=checksum(path),
                filename=path.name)
    return job, dict(job=job, items=[item], ready=1, selected=1, target=1, expected=1,
                     errors=0, empty=0, partial=False, native="completed", issues=[],
                     timings=dict(model_cost=dict(estimated_cny=0, requests=0, metered_requests=0)))


def worker(payload):
    from .native import RUN, configure
    if Path(payload["home"]).name.endswith("-cpu"):
        from .cpu import configure
    configure("b")
    from clipper.batch import Batch, Selected
    from clipper.media import Span
    from clipper.timeline import Timeline

    home = Path(payload["home"]).resolve()
    check(home.parent == RUN and home.name.startswith("desk-"))
    folder = home / "sources" / identifier(payload["key"])
    sources = [folder / f"{int(i)}.media" for i in payload["indices"]]
    layout, context, pick = payload["edit"]
    Selected.model_validate(pick)
    batch = SimpleNamespace(sources=sources, timeline=Timeline.model_validate(layout), context=context)
    spans = tuple(Span(**s) for s in pick.get("spans", [])) or (Span(pick["start_ms"], pick["end_ms"]),)
    options = {k:pick[k] for k in ("attenuation_db", "tail_fade_ms", "tail_hold_ms") if pick.get(k)}
    path = local_path(home, payload["job"], payload["key"])
    check(not path.exists())
    from tempfile import TemporaryDirectory
    with TemporaryDirectory(dir=path.parent, prefix=".render-") as staging:
        temp = Path(staging) / "clip.mp4"
        Batch.render_spans(batch, spans, temp, payload["variant"], **options)
        if os.name == "nt":
            temp.rename(path)
        else:
            os.link(temp, path)


if __name__ == "__main__":
    worker(json.load(sys.stdin))
