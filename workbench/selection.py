"""Local, read-only ranking from accepted edit maps. Never changes engine decisions."""

import hashlib
import json
import sqlite3
import subprocess
from collections import Counter, defaultdict
from contextlib import closing

from .contracts import check, version
from .intake import Gate, stamp


def reader(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3))


def b_record(home, batch, job):
    """Match both checkpoints to the same native submission and clock."""
    with reader(home / "highlight/jobs/jobs.sqlite3") as con:
        rows = dict(con.execute(
            """SELECT checkpoints.stage,payload FROM checkpoints JOIN episodes ON episodes.id=job_id
               WHERE job_id=? AND batch_id=? AND checkpoints.stage IN ('merge','decision')""",
            (job, batch),
        ))
        merge, decision = (json.loads(rows[k]) for k in ("merge", "decision"))
        ctx = decision["context"]
        layout = merge["data"]
        raw = json.dumps(layout, sort_keys=True, separators=(",", ":")).encode()
        check(merge["state"] == decision["state"] == "ready"
              and merge["context"]["inputs"] == ctx["inputs"]
              and hashlib.sha256(raw).hexdigest() == ctx["layout"])
        files = {k: json.loads(v) for k, v in con.execute(
            """SELECT stage,payload FROM checkpoints WHERE job_id=? AND stage LIKE 'export/%'""",
            (job,),
        )}
    return layout, ctx, decision["data"]["highlights"], files


def high_info(record, episodes, item):
    layout, ctx, winners, files = record
    rank = int(item["label"])
    check(1 <= rank <= len(winners) and len(episodes) == len(layout["ends"]))
    pick = winners[rank-1]
    spans = []
    pos = 0
    for cut in pick.get("spans") or [pick]:
        lo, hi = cut["start_ms"], cut["end_ms"]
        before = pos
        for track in layout["tracks"]:
            start, end = max(lo, track["start"]), min(hi, track["end"])
            if end > start:
                ep = episodes[track["number"] - 1]
                spans.append((ep["sha256"], start - track["start"], end - track["start"], pos))
                pos += end - start
        check(pos > before and pos - before == hi - lo)
    output = files.get(f"export/{rank}/{item['variant']}", {})
    score = pick.get("quality_score")
    check(type(score) is int and 0 <= score <= 100)
    review = pick.get("review") or {}
    notes = [f"高光原生评分 {score}", "开场 / 冲突 / 结尾 " +
             " / ".join(str(review.get(k, "—")) for k in ("opening", "conflict", "ending"))]
    if pick.get("labels"):
        notes.append("有原生复看提示")
    return spans, score, notes, output.get("sha256"), output.get("path")


def drama_info(con, attempt, item, sources):
    row = con.execute(
        """SELECT j.batch_id,j.bundle_hash,json_extract(j.manifest_json,'$.files[0].sha256'),
              json_extract(j.manifest_json,'$.files[0].path'),c.payload
           FROM jobs j JOIN checkpoints c ON c.job_id=j.job_id
           WHERE j.job_id=? AND j.status='succeeded' AND c.stage='enhanced'
             AND c.item_key='delivery'""", (item["job"],)
    ).fetchone()
    check(row and (row[0] == attempt["batch"] or
                   (row[0] is None and attempt["batch"] == item["job"])))
    data = json.loads(row[4])["value"]
    plan = data["plan"]
    check(data["sha256"] == row[2] and plan["bundle_hash"] == row[1])
    spans = []
    for segment in plan["render_map"]["segments"]:
        digest = segment["source_hash"]
        start, end = segment["source_start_ms"], segment["source_end_ms"]
        check(sources[segment["episode_index"]] == digest and 0 <= start < end)
        spans.append((digest, start, end, segment["output_start_ms"]))
    report = data["report"]
    checks = {c["name"] for c in report["checks"] if c["verdict"] == "pass"}
    required = {"video_duration", "video_map", "audio_present", "audio_duration", "audio_map", "av_sync"}
    check(spans and report["verdict"] == "pass" and required <= checks)
    story = plan.get("story") or {}
    endpoints = sum(bool(story.get(k)) for k in ("opening", "payoff"))
    summary = data["summary"]
    proof = summary.get("story") or {}
    chains = min(3, proof.get("complete_chains", 0))
    # Only the accepted enhancement has event evidence for the delivered edit.
    events = data["event_review"]["events"] if summary["event_review"] == "matched" else []
    points = 40 + 10 * endpoints + 5 * chains
    notes = ["六项技检 +40", f"开场与结尾证据 +{10*endpoints}", f"完整剧情链 +{5*chains}"]
    for name, title, cap in (("picture", "画面", 10), ("speech", "对白", 15)):
        records = [e[name] for e in events if e.get(name)]
        if records:
            hits = sum(r.get("status") == "matched" for r in records)
            gain = round(cap * hits / len(records))
            points += gain
            notes.append(f"{title}匹配 {hits}/{len(records)} +{gain}")
        else:
            notes.append(title + "缺少成片级证据")
    return spans, points, notes, row[2], row[3]


def candidates(db, row):
    return candidates_from(db.root, row, db.marks(row["id"]))


def candidates_from(home, row, reviews):
    """Score the exact supplied attempts, including read-only peer history."""
    episodes = row["plan"]["episodes"]
    check(row["sealed"] and stamp(episodes) == row["plan"]["fingerprint"])
    sources = {e["episode_index"]: e["sha256"] for e in episodes}
    marks = Counter((m["id"], m["job"], m["label"], m["variant"]) for m in reviews)
    result = []
    for a in row["latest"]:
        if a["state"] != "done":
            continue
        high = {}
        con = None
        try:
            for index, item in enumerate(a["live"].get("items", [])):
                if not item.get("path"):
                    continue
                side, job = a["side"], item["job"]
                try:
                    if side == "a":
                        if con is None:
                            con = sqlite3.connect((home / "auto/data/jobs.sqlite3").resolve().as_uri() +
                                                  "?mode=ro", uri=True, timeout=3)
                        info = drama_info(con, a, item, sources)
                    else:
                        focus = row["plan"].get("focus") or {}
                        origin = focus.get("job", job)
                        if origin not in high:
                            high[origin] = b_record(home, focus.get("batch", a["batch"]), origin)
                        info = high_info(high[origin], episodes, item)
                    spans, score, notes, digest, path = info
                    if item.get("local_sha256"):
                        digest = item["local_sha256"]
                        from .output import local_path
                        path = local_path(home, job, row["id"])
                    check(digest and path)
                except (sqlite3.Error, ValueError, KeyError, TypeError, IndexError, AttributeError, OSError):
                    spans, score, notes, digest, path = [], None, ["缺少可核验的剪辑记录"], None, None
                count = marks[a["id"], job, item["label"], item["variant"]]
                if count:
                    notes.append(f"{count} 处人工标记，暂不推荐")
                result.append(dict(
                    ref=f"{a['id']}/{index}", side=side, label=item["label"], job=job,
                    version=version(item), marks=count, spans=spans, sha=digest,
                    path=path, score=score, notes=notes,
                ))
        finally:
            if con is not None:
                con.close()
    return result


def merged(spans):
    by_source = defaultdict(list)
    for digest, start, end, _ in sorted(spans):
        runs = by_source[digest]
        if runs and runs[-1][1] >= start:
            runs[-1] = (runs[-1][0], max(end, runs[-1][1]))
        else:
            runs.append((start, end))
    return by_source, sum(b-a for runs in by_source.values() for a,b in runs)


def similarity(left, right):
    a, x = left
    b, y = right
    if not x or not y:
        return 0
    shared = sum(max(0, min(q, t) - max(p, s))
                 for src in a.keys() & b.keys() for p,q in a[src] for s,t in b[src])
    return shared / min(x, y)


def overlap(a, b):
    return similarity(merged(a), merged(b))


def recommend(rows, limit):
    if not 1 <= limit <= 100:
        raise Gate("推荐数量须为 1 至 100")
    return rank_all(rows, limit)


def rank_all(rows, limit):
    """Deduplicate the complete pool before limiting picks or presenting pages."""
    ordered = sorted(rows, key=lambda x: (bool(x["marks"]), x["score"] is None,
                     -(x["score"] or 0), x["version"] == "prefixed", x.get("order", x["ref"])))
    items, leaders = [], []
    maps = {x["ref"]: merged(x["spans"]) for x in ordered}
    for x in ordered:
        entry = {k:v for k,v in x.items() if k not in ("path", "spans", "sha")}
        items.append(entry)
        if x["score"] is None or x["marks"]:
            continue
        best = 0
        for y in leaders:
            if x["sha"] and x["sha"] == y["sha"]:
                entry.update(reason="文件相同", similar=y["ref"], overlap=100)
                break
            if x["side"] == y["side"] == "b" and x["job"] == y["job"] and x["label"] == y["label"]:
                entry.update(reason="同一高光的另一版本", similar=y["ref"], overlap=100)
                break
            ratio = similarity(maps[x["ref"]], maps[y["ref"]])
            if ratio >= .80 and ratio > best:
                best = ratio
                entry.update(reason="时间线相近", similar=y["ref"], overlap=round(100*ratio))
        if "similar" not in entry:
            leaders.append(x)
    return dict(items=items, picks=[x["ref"] for x in leaders[:limit]], unique=len(leaders))


def frame(path, ms):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-ss", f"{ms/1000:.3f}",
           "-protocol_whitelist", "file", "-i", str(path), "-frames:v", "1",
           "-vf", "scale=16:16:flags=area,format=gray", "-f", "rawvideo", "-"]
    try:
        return subprocess.check_output(cmd, timeout=15, stderr=subprocess.DEVNULL)
    except subprocess.SubprocessError:
        raise Gate("无法提取比对帧") from None


def compare_frames(left, right, path_a, path_b):
    parts = [(max(s,p), min(t,q), a-s, b-p) for src,s,t,a in left["spans"]
             for other,p,q,b in right["spans"] if other == src and min(t,q)-max(s,p) > 250]
    total = sum(y-x for x,y,_,_ in parts)
    usable = matched = 0
    for fraction in (.2, .5, .8):
        offset = int(total * fraction)
        for x,y,a,b in parts:
            if offset >= y-x:
                offset -= y-x
                continue
            f = frame(path_a, x+offset+a)
            g = frame(path_b, x+offset+b)
            if all(len(v) == 256 and max(v)-min(v) >= 24 for v in (f,g)):
                usable += 1
                matched += sum(abs(i-j) for i,j in zip(f,g)) <= 256*12
            break
    return dict(usable=usable, matched=matched)
