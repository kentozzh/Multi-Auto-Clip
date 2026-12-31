"""Read-only native-to-export integrity checks plus full A/V decode of each archived file."""

import argparse
import json
import math
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from .contracts import identifier, version
from .intake import Gate, checksum, stamp
from .native import ROOT, RUN
from .output import local_path, published
from .portable import output_path


def check_report(data):
    """Audit a whole export, including coverage and linkage to its archive receipts."""
    choice, plan = data["choice"], data["series"]
    expected = set()
    complete = data["status"] == "全部交付"
    first = plan["first"]
    if f := plan.get("focus"):
        if choice["sides"] != [f["side"]] or choice["max_files"] != 1:
            raise Gate("单条交付范围不符")
        expected.add((f["side"], f["label"], f["variant"]))
    elif "a" in choice["sides"]:
        expected.update(
            ("a", f"{i}–{i + w - 1}", "enhanced")
            for w in (2, 3, 4)
            for i in range(first, first + len(plan["episodes"]) - w + 1)
        )
    if not plan.get("focus") and "b" in choice["sides"]:
        # Bound matrix construction even if a report sets an enormous target.
        if complete and choice["target"] > len(data["files"]):
            raise Gate("高光数量不符")
        if complete:
            expected.update(
                ("b", str(i), v)
                for i in range(1, choice["target"] + 1)
                for v in choice["variants"]
            )
    ready = set()
    scope = data.get("scope")
    for a in data["attempts"]:
        if scope and scope.get("attempt_id") not in (None, a["id"]):
            raise Gate("尝试与导出范围不符")
        if a["state"] in ("isolated", "unknown"):
            continue
        for item in a["live"].get("items", []):
            if scope and scope.get("version") not in (None, version(item)):
                continue
            if item.get("path"):
                ready.add(
                    (
                        a["side"],
                        a["attempt"],
                        a["batch"],
                        item["job"],
                        item["label"],
                        item["variant"],
                        item["path"],
                    )
                )
    archived = {
        (d["job"], d["source"], d["name"], d["sha256"], d["size"])
        for e in data["events"]
        if e["type"] == "archived"
        for d in [e["details"]]
    }
    seen = set()
    for f in data["files"]:
        key = (f["side"], f["label"], f["variant"])
        if (
            key in seen
            or (scope and scope.get("version") not in (None, version(f)))
            or (
                f["side"],
                f["attempt"],
                f["batch"],
                f["job"],
                f["label"],
                f["variant"],
                f["path"],
            )
            not in ready
            or (f["job"], f["path"], Path(f["file"]).name, f["sha256"], f["bytes"])
            not in archived
        ):
            raise Gate("归档与原任务或版本不一致")
        seen.add(key)
    if scope and (len(seen) != len(ready) or data["missing"]):
        raise Gate("分组交付存在缺口")
    if complete and (
        seen != expected or len(seen) != choice["max_files"] or data["missing"]
    ):
        raise Gate("全剧交付存在缺口")


def native_info(home, item):
    a = item["side"] == "a"
    folder = home / ("auto/data" if a else "highlight/jobs")
    with closing(
        sqlite3.connect((folder / "jobs.sqlite3").as_uri() + "?mode=ro", uri=True)
    ) as db:
        if a:
            row = db.execute(
                "SELECT manifest_json FROM jobs WHERE job_id=? AND batch_id IS ? AND status='succeeded'",
                (item["job"], None if item["batch"] == item["job"] else item["batch"]),
            ).fetchone()
            if not row:
                raise Gate("没有通过审核的原生任务")
            manifest = json.loads(row[0])
            files = manifest["files"]
            info = next((f for f in files if f["name"] == "clip.mp4"), None)
            if not info:
                raise Gate("混剪清单缺少成片")
            fields = {"used": manifest.get("used_episode_ids"), "delivery_mode": manifest.get("delivery_mode")}
        else:
            row = db.execute(
                """SELECT payload FROM checkpoints JOIN episodes ON episodes.id=job_id
                WHERE job_id=? AND batch_id=? AND checkpoints.stage=?""",
                (
                    item["job"],
                    item["batch"],
                    f"export/{item['label']}/{item['variant']}",
                ),
            ).fetchone()
            if not row:
                raise Gate("缺少原始高光")
            info = json.loads(row[0])
            if info["state"] != "ready":
                raise Gate("高光未就绪")
            fields = {}
    info["path"] = str(output_path(home, info["path"]))
    return info, fields


def native(home, item):
    if item["side"] == "b" and item["path"].startswith("/local/"):
        path = local_path(home, item["job"])
        if (item["job"] != item["batch"] or item["path"] != f"/local/{item['job']}/clip.mp4"
                or checksum(path) != item["local_sha256"]):
            raise Gate("重做文件不符")
        return item["local_sha256"]
    info, _ = native_info(home, item)
    path = published(home, item["side"], item["job"], info["path"])
    if (not path or path.stat().st_size != info["size_bytes"] or checksum(path) != info["sha256"]):
        raise Gate("成片与原生清单不符")
    return info["sha256"]


def packet_counts(packets, indices):
    # B-frames can be presented out of decode order. Check unique PTS
    # per stream while demanding strictly increasing decode timestamps.
    seen = {i: set() for i in indices}
    last = {}
    for p in packets:
        i = p["stream_index"]
        if i not in seen:
            continue
        if (i in last and p["dts"] <= last[i]) or p["pts"] in seen[i]:
            raise Gate("媒体包时间戳异常")
        last[i] = p["dts"]
        seen[i].add(p["pts"])
    if not all(seen.values()):
        raise Gate("音视频轨道为空")
    return {i: len(v) for i, v in seen.items()}


def verify(home, directory, item):
    path = (directory / item["file"]).resolve()
    if (
        not path.is_relative_to(directory)
        or path.stat().st_size != item["bytes"]
        or checksum(path) != item["sha256"]
        or native(home, item) != item["sha256"]
    ):
        raise Gate("交付校验不符")
    info = json.loads(
        subprocess.check_output(
            [
                ROOT / "tools/ffprobe.exe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=index,codec_type,codec_name,width,height,avg_frame_rate,time_base:packet=stream_index,pts,dts",
                "-of",
                "json",
                path,
            ],
            timeout=60,
        )
    )
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    length = float(info["format"]["duration"])
    if (
        not math.isfinite(length)
        or length <= 0
        or not any(s["codec_type"] == "audio" for s in info["streams"])
    ):
        raise Gate("缺失音轨或时长")
    audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
    counts = packet_counts(info["packets"], [video["index"], audio["index"]])
    decoded = subprocess.run(
        [
            ROOT / "tools/ffmpeg.exe",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-err_detect",
            "explode",
            "-threads",
            "2",
            "-i",
            path,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-fps_mode",
            "passthrough",
            "-enc_time_base:v",
            "demux",
            "-f",
            "null",
            "-",
        ],
        check=True,
        stderr=subprocess.PIPE,
        timeout=600,
    )
    if decoded.stderr.strip():
        raise Gate(decoded.stderr[:500].decode(errors="replace"))
    return {
        "side": item["side"],
        "label": item["label"],
        "variant": item["variant"],
        "sha256": item["sha256"],
        "bytes": item["bytes"],
        "seconds": length,
        "stream": video,
        "audio": audio,
        "packets": counts,
    }


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("report", type=Path)
    cli.add_argument("--name", default="v1")
    cli.add_argument("--source", type=Path)
    args = cli.parse_args()
    path = args.report.resolve()
    data = json.loads(path.read_text(encoding="utf8"))
    check_report(data)
    home = RUN / ("desk-" + identifier(args.name))
    master = home / "sources" / identifier(data["id"])
    plan = data["series"]
    if plan["fingerprint"] != stamp(plan["episodes"]):
        raise Gate("母本清单已变化")
    for e in plan["episodes"]:
        media = master / f"{e['episode_index']}.media"
        if media.is_file():
            if checksum(media) != e["sha256"] or media.stat().st_size != e["size"]:
                raise Gate("母本校验失败")
        elif not args.source:
            raise Gate("工作台原片已清理或不可用，请通过 --source 指定原片目录进行完整审计")
        if args.source:
            original = (args.source / e["original"]).resolve()
            if (
                original.parent != args.source.resolve()
                or checksum(original) != e.get("original_sha256", e["sha256"])
            ):
                raise Gate("原片不符")
    files = data["files"]
    if not files or len({x["file"].casefold() for x in files}) != len(files):
        raise Gate("缺少或重复交付")
    folder = home / ("audit-" + uuid4().hex[:10])
    folder.mkdir()
    print(folder.name, len(files), flush=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        for i, r in enumerate(
            pool.map(lambda x: verify(home, path.parent, x), files), 1
        ):
            with (folder / f"file-{i}.json").open("x") as f:
                json.dump(r, f)
            if i % 10 == 0:
                print(i, flush=True)
    with (folder / "result.json").open("x") as f:
        json.dump(
            {
                "verified": len(files),
                "report_sha256": checksum(path),
                "episodes": len(plan["episodes"]),
                "originals": bool(args.source),
                "missing": len(data["missing"]),
            },
            f,
        )
    print("Verified", len(files), flush=True)


if __name__ == "__main__":
    main()
