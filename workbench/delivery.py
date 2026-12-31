"""Verify the engine's single published file and record a receipt in place."""

import json
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from . import intake
from .contracts import GROUPS, check, identifier, version
from .intake import Gate, checksum
from .audit import native_info
from .output import directory, local_path, output_root


def folder(root, row, db):
    plan = row["plan"]
    if original := (plan.get("focus") or {}).get("parent"):
        plan = db.view(identifier(original))["plan"]
    if root != output_root(db.root):
        raise Gate("仅允许使用项目 output 目录")
    return directory(root, plan["title"])


def metadata(db, key, aid, address, digest):
    with db.tx(False) as con:
        row = con.execute(
            """SELECT details FROM events WHERE task=? AND type IN ('archived','metadata')
            AND json_extract(details,'$.id')=? AND json_extract(details,'$.source')=?
            AND json_extract(details,'$.sha256')=? ORDER BY rowid DESC LIMIT 1""",
            (key, aid, address, digest),
        ).fetchone()
    return json.loads(row[0]).get("metadata", {}) if row else {}


def deliver(db, root, row, a, item):
    return verified(db, root, row, a, item)[0]


def identity(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def matches_receipt(home, path, size, digest):
    """Read-only check of a saved delivery without creating receipts or events."""
    try:
        p = Path(path)
        if (p.parent.parent.parent != output_root(home) or p.resolve(strict=True) != p
                or p.suffix != ".mp4" or not p.is_file()):
            return False
        before = identity(p)
        return before[2] == size > 0 and checksum(p) == digest and identity(p) == before
    except (Gate, OSError, RuntimeError):
        return False


def verified(db, root, row, a, item):
    variant = item["variant"]
    job = identifier(item["job"])
    address = item["path"]
    is_a = a["side"] == "a"
    expected = (
        f"/jobs/{job}/artifacts/clip.mp4"
        if is_a
        else f"/episodes/{job}/outputs/{int(item['label'])}/{variant}"
    )
    local = None
    if not is_a and (f := row["plan"].get("focus")):
        check(f["side"] == "b" and f["variant"] == variant and f["label"] == item["label"]
              and job == a["batch"] and item.get("local_sha256"))
        local = local_path(db.root, job, row["id"])
        expected = f"/local/{job}/clip.mp4"
    check(address == expected and (variant == "enhanced") == is_a)
    series = folder(root, row, db)
    group = directory(root, series.name, variant)
    with db.tx(False) as con:
        rows = con.execute(
            "SELECT archive,size,sha256 FROM files WHERE attempt_id=? AND path=?",
            (a["id"], address),
        ).fetchall()
    for archive, size, digest in rows:
        p = series / archive
        if p.parent != group or not p.is_file() or p.resolve() != p:
            continue
        before = identity(p)
        if before[2] == size and checksum(p) == digest and identity(p) == before:
            item.update(metadata(db, row["id"], a["id"], address, digest))
            return p, digest, before
    if rows or item.get("archived_only"):
        raise Gate("output 中的成片缺失或已变化")
    if local:
        path, digest, fields = local, item["local_sha256"], {}
        size = path.stat().st_size
    else:
        try:
            info, fields = native_info(db.root, dict(item, side=a["side"], batch=a["batch"]))
        except sqlite3.Error as exc:
            raise Gate("无法读取成片清单") from exc
        path = Path(info["path"])
        size, digest = info["size_bytes"], info["sha256"]
    if (path.parent != group or path.suffix != ".mp4" or path.resolve() != path
            or not path.is_file() or not size):
        raise Gate("成片不在指定 output 目录中")
    before = identity(path)
    if before[2] != size or checksum(path) != digest or identity(path) != before:
        raise Gate("成片与原生清单不符")
    item.update(fields)
    with db.tx() as con:
        con.execute("INSERT INTO files VALUES(?,?,?,?,?)",
                    (a["id"], address, path.relative_to(series).as_posix(), size, digest))
        db.event(con, row["id"], "archived", id=a["id"], job=job, source=address,
                 size=size, sha256=digest, name=path.name, metadata=fields)
    return path, digest, before


def recover_archives(db, root, row, attempt, live):
    prior = {
        (v["job"], v["label"], v["variant"]): v
        for v in attempt["live"].get("items", [])
    }
    for item in live["items"]:
        if item["path"]:
            continue
        old = prior.get((item["job"], item["label"], item["variant"]))
        if not old or not old["path"]:
            continue
        candidate = {**item, "path": old["path"], "archived_only": True}
        try:
            deliver(db, root, row, attempt, candidate)
        except (Gate, OSError):
            continue
        item.update(candidate)
        live["archived_only"] = live.get("archived_only", 0) + 1


def export(c, root, key, attempt=None, variant=None):
    if variant is not None and variant not in {*GROUPS, "base", "fallback", "未知"}:
        raise Gate("导出版本无效")
    row = c.db.view(key)
    group = folder(root, row, c.db)
    group.mkdir(parents=True, exist_ok=True)
    tasks = (
        [a for a in row["attempts"] if a["id"] == attempt] if attempt is not None else row["latest"]
    )
    if not tasks:
        raise Gate("无可导出的任务")
    files = []
    missing = []
    unselected = 0
    for a in tasks:
        if a["state"] in {"isolated", "unknown"}:
            missing.append({"side": a["side"], "reason": "批次尚未核实，禁止导出"})
            continue
        live = a["live"]
        if a["side"] == "b" and a["state"] == "done" and "selected" in live:
            # A failed shortlist produces no item rows. Keep the gap bounded even
            # for a very large custom target, one count per requested variant.
            gap = row["choice"]["target"] - live["selected"]
            for kind in row["choice"]["variants"]:
                if gap > 0 and variant in (None, kind):
                    unselected += gap
                    missing.append(dict(side="b", variant=kind, count=gap,
                                        reason=live.get("reason") or "高光入选不足"))
        for item in a["live"].get("items", []):
            if variant and version(item) != variant:
                continue
            if not item["path"]:
                missing.append(item)
                continue
            try:
                p, digest, checked = verified(c.db, root, row, a, item)
                if a["side"] == "b":
                    item["delivery_mode"] = item["variant"]
                    item["duration_ms"] = round(intake.probe(p, item["label"]) * 1000)
                elif "delivery_mode" in item and item["delivery_mode"] is None:
                    item["delivery_mode"] = "native"
                if p.is_symlink() or identity(p) != checked:
                    raise Gate("归档在核验后已变化")
                files.append(
                    {
                        **item,
                        "side": a["side"],
                        "batch": a["batch"],
                        "attempt": a["attempt"],
                        "file": p.relative_to(group).as_posix(),
                        "bytes": checked[2],
                        "sha256": digest,
                    }
                )
            except (OSError, KeyError, ValueError):
                missing.append({**item, "reason": "源不可用或完整性校验失败"})
    if variant and not files and not missing:
        raise Gate("所选版本没有匹配的成片")
    scoped = attempt is not None or variant is not None
    by_digest = {}
    for item in files:
        by_digest.setdefault(item["sha256"], []).append(item["file"])
    missing_count = len(missing) + sum(m.get("count", 1) - 1 for m in missing)
    report = {
        "time": time.time(),
        "series": row["plan"],
        "id": key,
        "choice": row["choice"],
        "timing": row["timing"],
        "status": "分组导出" if scoped else row["status"],
        "scope": {"attempt_id": attempt, "version": variant} if scoped else None,
        "files": files,
        "unique_files": len(by_digest),
        "duplicates": [{"sha256": digest, "files": names}
                       for digest, names in by_digest.items() if len(names) > 1],
        "unselected_files": unselected,
        "missing_count": missing_count,
        "missing": missing,
        "attempts": tasks,
        "events": c.db.events(key),
    }
    path = group / ("report-" + uuid4().hex[:10] + ".json")
    with path.open("x", encoding="utf8") as out:
        json.dump(report, out, ensure_ascii=False, indent=2)
    return {
        "files": len(files),
        "unique_files": len(by_digest),
        "missing": missing_count,
        "report_path": str(path),
        "report": path.relative_to(root.resolve()).as_posix(),
    }
