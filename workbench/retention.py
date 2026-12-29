"""Local desk retention. Only the process owning desk.lock runs maintenance."""

import json
import logging
import re
import sqlite3
import stat
import time
from contextlib import closing, nullcontext
from threading import Event

from .batch_store import bump
from .intake import Gate, checksum, stamp
from .output import METHODS, output_root


DAY = 86400
LOG = logging.getLogger(__name__)
ID = re.compile(r"[0-9a-f]{32}")
TEMP = re.compile(r"[0-9a-f]{32}\.(part|orphan)")
MASTER = re.compile(r"([0-9a-f]{64})-([0-9]+)")
STAGE = re.compile(r"\.(?:delivery-[0-9a-f]{32}|render)-[a-z0-9_]{8}")


def expire_snapshots(db, now):
    """Discard only expired previews/pages, preserving accepted copies and their parents."""
    with db.tx() as con:
        con.execute("""DELETE FROM mcp_snapshots WHERE expires<=?
            AND id NOT IN (SELECT parent_id FROM mcp_snapshots WHERE parent_id IS NOT NULL)
            AND id NOT IN (SELECT snapshot_id FROM mcp_batches)
            AND id NOT IN (SELECT plan_id FROM mcp_batches WHERE plan_id IS NOT NULL)""", (now,))


def plain(path):
    if path.resolve() != path or path.is_symlink():
        raise Gate("清理路径被重定向")
    return path


def unlink(path, shared=None):
    """Windows shares the read-only attribute between names for the same file."""
    if not plain(path).exists():
        return
    if not path.is_file():
        raise Gate("清理对象不是文件")
    try:
        path.unlink()
    except PermissionError:
        if path.stat().st_nlink > 1 and not shared:
            raise
        path.chmod(stat.S_IWRITE | stat.S_IREAD)
        try:
            path.unlink()
        finally:
            if path.exists():
                path.chmod(stat.S_IREAD)
            elif shared:
                shared.chmod(stat.S_IREAD)


def cleanup_stages(root, cutoff):
    """Only abandoned private staging directories, never a published MP4 or report."""
    if not plain(root).is_dir():
        return
    for series in root.iterdir():
        if not series.is_dir() or series.resolve() != series:
            continue
        for method in METHODS.values():
            group = series / method
            if not group.is_dir() or group.resolve() != group:
                continue
            for stage in group.glob(".*"):
                if not STAGE.fullmatch(stage.name) or not plain(stage).is_dir():
                    continue
                children = list(stage.iterdir())
                if stage.stat().st_mtime >= cutoff or any(
                    p.name != "clip.mp4" or not plain(p).is_file() or p.stat().st_mtime >= cutoff
                    for p in children
                ):
                    continue
                for p in children:
                    unlink(p)
                stage.rmdir()


def _cancel_managed(con, key, now):
    links = con.execute("SELECT task_id,kind FROM mcp_links WHERE desk_task=?", (key,)).fetchall()
    if not links:
        return
    task_id, kind = links[0]
    row = con.execute("""SELECT t.batch_id,t.payload FROM mcp_tasks t
        JOIN mcp_batches b ON b.id=t.batch_id
        WHERE t.id=? AND t.state='ready' AND b.state='ready'
          AND json_extract(b.payload,'$.import_only')=1
          AND NOT EXISTS (SELECT 1 FROM mcp_links WHERE task_id=t.id AND desk_task<>?)
          AND NOT EXISTS (SELECT 1 FROM mcp_protected WHERE desk_task=? AND task_id<>t.id)
          AND NOT EXISTS (SELECT 1 FROM mcp_copying WHERE desk_task=?)
          AND NOT EXISTS (SELECT 1 FROM mcp_analysis_holds WHERE desk_task=?)
          AND NOT EXISTS (SELECT 1 FROM mcp_operations WHERE task_id=t.id
            AND (kind NOT IN ('import','transfer') OR state<>'completed'))""",
                      (task_id, key, key, key, key)).fetchone()
    if len(links) != 1 or kind != "master" or not row:
        raise Gate("受管任务仍有依赖或已开始制作，无法取消草稿")
    payload = json.loads(row["payload"])
    payload["skip_reasons"].append(dict(branch="import", code="DRAFT_CANCELLED"))
    con.execute("""UPDATE mcp_tasks SET state='skipped',payload=?,revision=revision+1,updated=?
                   WHERE id=?""", (json.dumps(payload), now, task_id))
    con.execute("UPDATE mcp_batches SET state='failed' WHERE id=?", (row["batch_id"],))
    bump(con, row["batch_id"], now)
    con.execute("DELETE FROM mcp_holds WHERE task_id=?", (task_id,))


def cancel_draft(db, library, key):
    """Reserve the draft for cleanup in the same transaction boundary as confirm."""
    if not ID.fullmatch(key):
        raise Gate("任务标识无效")
    with db.locks[key]:
        with db.tx() as con:
            row = con.execute("""SELECT plan FROM series WHERE id=? AND sealed=1
                AND choice IS NULL AND submitted IS NULL
                AND NOT EXISTS (SELECT 1 FROM attempts WHERE task=?)""", (key, key)).fetchone()
            if not row:
                raise Gate("只能取消待确认的任务，请刷新后查看任务状态")
            plan = json.loads(row["plan"])
            if stamp(plan["episodes"]) != plan["fingerprint"]:
                raise Gate("封存清单校验失败")
            now = time.time()
            _cancel_managed(con, key, now)
            con.execute("INSERT OR IGNORE INTO retention(task,ended) VALUES(?,?)", (key, now))
        try:
            release_task(db, library, key)
        except (OSError, Gate, sqlite3.Error):
            if not db.retention:
                raise Gate("清理未完成，请解除文件占用后重新点击取消任务") from None
            LOG.exception("Cancelled draft cleanup pending for %s", key)
            db.retention.wake.set()
            return True
    return False


def _failed_receipts(con, key):
    """An unsealed draft has no fingerprint. Only committed transfers prove ownership."""
    return con.execute("""SELECT json_extract(e.details,'$.index') episode_index,
            json_extract(e.details,'$.size') size,json_extract(e.details,'$.sha256') sha256
        FROM events e JOIN mcp_links l ON l.desk_task=e.task AND l.kind='master'
        JOIN mcp_operations o ON o.task_id=l.task_id AND o.kind='transfer' AND o.state='completed'
            AND o.id=json_extract(e.details,'$.transfer_id')
            AND json_extract(o.payload,'$.index')=json_extract(e.details,'$.index')
        WHERE e.task=? AND e.type='received'""", (key,)).fetchall()


def release_task(db, library, key):
    if not ID.fullmatch(key):
        raise Gate("原片任务标识无效")
    with db.locks[key]:
        with db.tx(False) as con:
            row = con.execute("""SELECT plan, submitted, sealed, EXISTS (SELECT 1 FROM mcp_links
                WHERE desk_task=series.id) managed FROM series JOIN retention ON task=id
                WHERE task=? AND released IS NULL
                AND NOT EXISTS (SELECT 1 FROM mcp_protected WHERE desk_task=series.id)
                AND NOT EXISTS (SELECT 1 FROM mcp_copying WHERE desk_task=series.id)
                AND NOT EXISTS
                (SELECT 1 FROM attempts WHERE task=? AND state NOT IN ('done','rejected','cancelled'))""",
                              (key, key)).fetchone()
            if not row:
                return
            failed = not row["sealed"]
            if failed:
                episodes = _failed_receipts(con, key)
        cancelled = row["submitted"] is None
        plan = json.loads(row["plan"])
        if not failed:
            episodes = plan["episodes"]
            if stamp(episodes) != plan["fingerprint"]:
                raise Gate("封存清单校验失败")
        folder = plain(db.sources / key)
        if cancelled and not failed and folder.exists():
            for path in folder.iterdir():
                if TEMP.fullmatch(path.name):
                    unlink(path)
        for ep in episodes:
            digest, size = ep["sha256"], int(ep["size"])
            if not re.fullmatch("[0-9a-f]{64}", digest):
                raise Gate("母本摘要无效")
            path = plain(folder / f"{int(ep['episode_index'])}.media")
            with library.lock(digest) if library else nullcontext():
                master = plain(library.pool / f"{digest}-{size}") if library else None
                if path.exists():
                    if path.stat().st_size != size:
                        raise Gate("母本大小异常")
                    linked = master and master.is_file() and path.samefile(master)
                    if failed and ((library and not linked) or checksum(path) != digest):
                        raise Gate("接收文件与凭证不符")
                    unlink(path, master if linked else None)
                # An unsubmitted reuse or concurrent upload may still own a link.
                if master and master.is_file() and master.stat().st_nlink == 1:
                    if failed and (master.stat().st_size != size or checksum(master) != digest):
                        raise Gate("母本与凭证不符")
                    unlink(master)
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()
        with db.tx() as con:
            if library and failed:
                con.executemany("DELETE FROM master_refs WHERE task=? AND episode=? AND digest=? AND bytes=?",
                                [(key, e["episode_index"], e["sha256"], e["size"]) for e in episodes])
            elif library:
                con.execute("DELETE FROM master_refs WHERE task=?", (key,))
            if cancelled and not row["managed"]:
                if library:
                    con.execute("""DELETE FROM media_info WHERE cache_key IN (
                        SELECT json_extract(details,'$.cache_key') FROM events
                        WHERE task=? AND type IN ('probe_build','probe_rebuild','probe_hit')
                        EXCEPT SELECT json_extract(details,'$.cache_key') FROM events
                        WHERE task<>? AND type IN ('probe_build','probe_rebuild','probe_hit')
                    )""", (key, key))
                con.execute("DELETE FROM events WHERE task=?", (key,))
                con.execute("DELETE FROM retention WHERE task=?", (key,))
                con.execute("DELETE FROM series WHERE id=?", (key,))
            else:
                con.execute("UPDATE retention SET released=? WHERE task=?", (time.time(), key))
                db.event(con, key, "sources_released", episodes=len(episodes))


class Retention:
    def __init__(self, library):
        self.library = library
        self.db = library.db
        self.home = self.db.root
        self.wake = Event()
        self.db.retention = self

    @staticmethod
    def schedule(con, key=None):
        # Queue atomically with the last terminal transition. A startup scan also
        # accounts for pre-upgrade batches and interrupted maintenance.
        where = "AND s.id=?" if key else ""
        # Also recover pre-upgrade failures whose holds were already released.
        con.execute(f"""INSERT OR IGNORE INTO retention(task,ended)
            SELECT s.id,t.updated FROM series s JOIN mcp_links l ON l.desk_task=s.id
            JOIN mcp_tasks t ON t.id=l.task_id JOIN mcp_batches b ON b.id=t.batch_id
            JOIN mcp_reports r ON r.batch_id=b.id AND r.revision=b.revision
            WHERE s.sealed=0 AND s.submitted IS NULL AND l.kind='master' {where}
              AND t.state='failed' AND b.state IN ('completed','partial','failed')
              AND NOT EXISTS (SELECT 1 FROM attempts WHERE task=s.id)
              AND NOT EXISTS (SELECT 1 FROM mcp_protected WHERE desk_task=s.id)""",
                    (key,) if key else ())
        con.execute(f"""INSERT OR IGNORE INTO retention(task,ended)
            SELECT s.id, max(coalesce(a.finished,a.checked,a.started))
            FROM series s JOIN attempts a ON a.task=s.id
            WHERE s.sealed=1 AND s.submitted IS NOT NULL {where}
              AND NOT EXISTS (SELECT 1 FROM retention r WHERE r.task=s.id)
              AND NOT EXISTS (SELECT 1 FROM mcp_protected WHERE desk_task=s.id)
            GROUP BY s.id
            HAVING min(a.state IN ('done','rejected','cancelled'))=1
              AND count(DISTINCT a.side)=json_array_length(s.choice,'$.sides')""",
                    (key,) if key else ())

    def release(self, key):
        release_task(self.db, self.library, key)

    def drain(self):
        with self.db.tx(False) as con:
            tasks = con.execute("SELECT task FROM retention WHERE released IS NULL").fetchall()
        for key, in tasks:
            try:
                self.release(key)
            except (OSError, ValueError, KeyError, sqlite3.Error):
                LOG.exception("Source cleanup pending for %s", key)

    def interrupted(self, now):
        cutoff = now - DAY
        with self.db.tx(False) as con:
            busy = {v[0] for v in con.execute(
                "SELECT DISTINCT task FROM attempts WHERE state NOT IN ('done','rejected','cancelled')")}
        masters = {}
        for path in plain(self.library.pool).iterdir():
            if MASTER.fullmatch(path.name) and path.is_file() and path.resolve() == path:
                masters[path.stat().st_ino] = path
        for folder in plain(self.db.sources).iterdir():
            key = folder.name
            if (not ID.fullmatch(key) or key in busy or not folder.is_dir()
                    or folder.resolve() != folder):
                continue
            with self.db.locks[key]:
                for path in folder.iterdir():
                    if not TEMP.fullmatch(path.name) or path.resolve() != path or not path.is_file():
                        continue
                    try:
                        info = path.stat()
                        if info.st_mtime >= cutoff:
                            continue
                        if info.st_nlink == 1:
                            unlink(path)
                        elif master := masters.get(info.st_ino):
                            with self.library.lock(master.name[:64]):
                                if master.is_file() and path.samefile(master):
                                    unlink(path, master)
                    except OSError:
                        LOG.exception("Temporary media still in use for %s", key)
        # An interrupted import can leave just the canonical name, before
        # master_refs and the task's own link were committed.
        for path in masters.values():
            digest = path.name[:64]
            with self.library.lock(digest):
                if not path.exists() or path.stat().st_nlink != 1 or path.stat().st_mtime >= cutoff:
                    continue
                with self.db.tx(False) as con:
                    if con.execute("SELECT 1 FROM master_refs WHERE digest=?", (digest,)).fetchone():
                        continue
                unlink(path)
        if not busy:
            cleanup_stages(output_root(self.home), cutoff)

    def engine(self, side):
        folder = "auto/data" if side == "a" else "highlight/jobs"
        path = plain(self.home / folder / "jobs.sqlite3")
        return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)

    def expire_caches(self, now):
        # Shared entries have no task owner. Date writes, including replacement
        # writes, without re-reading payloads or changing the native cache schema.
        for path, table, key in [(self.db.file, "media_info", "cache_key"),
                                 (self.home / "auto/data/jobs.sqlite3", "cache", "item_key")]:
            if not path.exists():
                continue
            with closing(sqlite3.connect(plain(path).as_uri()+"?mode=rw", uri=True, timeout=1)) as con, con:
                con.execute("BEGIN IMMEDIATE")
                if not con.execute("SELECT 1 FROM sqlite_master WHERE name='cache_age'").fetchone():
                    con.execute("CREATE TABLE cache_age(k TEXT PRIMARY KEY, written REAL NOT NULL)")
                    con.execute("CREATE INDEX age_by_time ON cache_age(written)")
                    con.execute(f"INSERT INTO cache_age SELECT {key},? FROM {table}", (now,))
                    con.execute(f"""CREATE TRIGGER date_cache AFTER INSERT ON {table}
                        BEGIN INSERT OR REPLACE INTO cache_age VALUES(NEW.{key},strftime('%s','now')); END""")
                    con.execute(f"""CREATE TRIGGER forget_cache AFTER DELETE ON {table}
                        BEGIN DELETE FROM cache_age WHERE k=OLD.{key}; END""")
                con.execute(f"DELETE FROM {table} WHERE {key} IN (SELECT k FROM cache_age WHERE written<=?)",
                            (now - 30 * DAY,))

    def prune(self, key, now):
        with self.db.locks[key], self.db.locks["mcp-analysis"]:
            with self.db.tx(False) as con:
                if not con.execute("""SELECT 1 FROM retention WHERE task=? AND released IS NOT NULL
                    AND pruned IS NULL AND ended<=?
                    AND NOT EXISTS (SELECT 1 FROM mcp_analysis_holds WHERE desk_task=retention.task)
                    AND NOT EXISTS (SELECT 1 FROM mcp_protected WHERE desk_task=retention.task)""", (key, now - 30 * DAY)).fetchone():
                    return
            row = self.db.view(key)
            for attempt in row["attempts"]:
                batch, side = attempt["batch"], attempt["side"]
                if not batch or (side == "b" and row["plan"].get("focus")):
                    continue
                with self.db.tx(False) as con:
                    if con.execute("""SELECT 1 FROM attempts a LEFT JOIN retention r ON r.task=a.task
                        WHERE a.side=? AND a.batch=? AND (r.ended IS NULL OR r.ended>?
                          OR EXISTS (SELECT 1 FROM mcp_analysis_holds WHERE desk_task=a.task)
                          OR EXISTS (SELECT 1 FROM mcp_protected WHERE desk_task=a.task))""",
                                   (side, batch, now - 30 * DAY)).fetchone():
                        return
                with closing(self.engine(side)) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    if side == "a":
                        trim_mixed(con, batch)
                    else:
                        trim_highlights(con, batch)
            with self.db.tx() as con:
                for a in row["attempts"]:
                    for item in a["live"].get("items", []):
                        for name in ("review", "selection", "title"):
                            item.pop(name, None)
                    con.execute("UPDATE attempts SET live=? WHERE id=?", (json.dumps(a["live"]), a["id"]))
                con.execute("UPDATE retention SET pruned=? WHERE task=?", (now, key))
                self.db.event(con, key, "analysis_expired")

    def expire(self, now):
        if self.db.keys(active=True):
            return False
        self.expire_caches(now)
        with self.db.tx(False) as con:
            tasks = con.execute("""SELECT task FROM retention WHERE pruned IS NULL
                AND released IS NOT NULL AND ended<=?""", (now - 30 * DAY,)).fetchall()
        for key, in tasks:
            if self.db.keys(active=True):
                return False
            try:
                self.prune(key, now)
            except (OSError, ValueError, KeyError, sqlite3.Error):
                LOG.exception("Analysis expiration pending for %s", key)
        return True

    def run(self, stop):
        startup = True
        next_check = 0
        while not stop.is_set():
            self.wake.clear()
            try:
                if startup:
                    with self.db.tx() as con:
                        self.schedule(con)
                    startup = False
                    self.interrupted(time.time())
                self.drain()
                if time.monotonic() >= next_check:
                    idle = self.expire(time.time())
                    next_check = time.monotonic() + (3600 if idle else 60)
            except Exception:
                LOG.exception("Storage maintenance deferred")
            if not stop.is_set():
                self.wake.wait(60)


def trim_mixed(con, batch):
    jobs = con.execute("SELECT job_id,status FROM jobs WHERE coalesce(batch_id,job_id)=?", (batch,)).fetchall()
    for job, status in jobs:
        if status not in ("succeeded", "processing_failed", "rejected_input", "no_suitable_clip"):
            raise Gate("混剪尚未结束")
        con.execute("""DELETE FROM checkpoints WHERE job_id=?
            AND NOT (stage='enhanced' AND item_key='delivery')""", (job,))
        # Batch details need the delivery version but not the transcript or edit map.
        con.execute("""UPDATE checkpoints SET payload=json_object('value',json_object(
            'sha256',json_extract(payload,'$.value.sha256'),
            'summary',json_object('outcome',json_extract(payload,'$.value.summary.outcome'),
                                  'delivered_episode_count',json_extract(payload,'$.value.summary.delivered_episode_count'))))
            WHERE job_id=? AND stage='enhanced' AND item_key='delivery'""", (job,))


def trim_highlights(con, batch):
    for job, state in con.execute("SELECT id,state FROM episodes WHERE batch_id=?", (batch,)).fetchall():
        if state not in ("completed", "partial", "failed"):
            raise Gate("高光尚未结束")
        con.execute("""DELETE FROM checkpoints WHERE job_id=? AND stage NOT LIKE 'export/%'
                       AND stage NOT IN ('decision','result')""", (job,))
        con.execute("""UPDATE checkpoints SET payload=json_remove(payload,'$.context')
                       WHERE job_id=? AND stage LIKE 'export/%' AND json_valid(payload)""", (job,))
        # Native readiness enumerates the ranks by the length of this array.
        row = con.execute("SELECT payload FROM checkpoints WHERE job_id=? AND stage='decision'", (job,)).fetchone()
        if row:
            n = len(json.loads(row[0]).get("data", {}).get("highlights", []))
            con.execute("UPDATE checkpoints SET payload=? WHERE job_id=? AND stage='decision'",
                        (json.dumps({"data": {"highlights": [{} for _ in range(n)]}}), job))
