"""Opt-in immutable master references and a verified intake-only duration cache."""

import math
import os
import threading
from uuid import uuid4

from .intake import Gate, bind_receipt, checksum, draft, probe, publish, stamp
from .native import ROOT


class Library:
    # The workbench holds one deployment lock. Stripes also serialize simultaneous
    # uploads and reads by HTTP worker threads without locking unrelated tasks.
    def __init__(self, db, reader=probe, edition=None):
        self.db = db
        self.reader = reader
        self.edition = edition
        self.tool = ROOT / "tools/ffprobe.exe"
        self._version = None
        self._tool_lock = threading.Lock()
        self.locks = [threading.RLock() for _ in range(64)]
        self.pool = db.root / "masters"
        self.pool.mkdir(exist_ok=True)
        if self.pool.resolve().parent != db.root.resolve():
            raise Gate("受管目录无效")
        with db.tx() as sql:
            sql.executescript("""
                CREATE TABLE IF NOT EXISTS media_info(
                    cache_key TEXT PRIMARY KEY, seconds REAL NOT NULL, proof TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS master_refs(
                    task TEXT REFERENCES series(id), episode INTEGER, digest TEXT, bytes INTEGER,
                    linked INTEGER, PRIMARY KEY(task,episode));
                CREATE INDEX IF NOT EXISTS by_digest ON master_refs(digest);
            """)

    def version(self):
        if self.edition:
            return self.edition
        with self._tool_lock:
            st = self.tool.stat()
            identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            if not self._version or self._version[0] != identity:
                self._version = (identity, checksum(self.tool))
            return self._version[1]

    def lock(self, digest):
        return self.locks[int(digest[:4], 16) % len(self.locks)]

    def duration(self, task, path, i, digest, n):
        key = stamp(
            [
                "intake-v1",
                "mov",
                "v:0",
                "width,height",
                "format.duration",
                digest,
                n,
                self.version(),
            ]
        )
        with self.lock(digest):
            with self.db.tx(False) as sql:
                row = sql.execute(
                    "SELECT seconds,proof FROM media_info WHERE cache_key=?", (key,)
                ).fetchone()
            if (
                row
                and isinstance(row[0], (int, float))
                and math.isfinite(row[0])
                and row[0] > 0
                and row[1] == stamp([key, row[0]])
            ):
                self.db.record(task, "probe_hit", index=i, cache_key=key)
                return row[0]
            seconds = float(self.reader(path, i))
            if not math.isfinite(seconds) or seconds <= 0:
                raise Gate("探测时长无效")
            with self.db.tx() as sql:
                sql.execute(
                    "INSERT OR REPLACE INTO media_info VALUES(?,?,?)",
                    (key, seconds, stamp([key, seconds])),
                )
                self.db.event(
                    sql,
                    task,
                    "probe_rebuild" if row else "probe_build",
                    index=i,
                    cache_key=key,
                )
            return seconds

    def ensure(self, key, path, n, digest):
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_size != n
            or checksum(path) != digest
        ):
            with self.db.tx() as sql:
                tasks = {key} | {
                    v[0]
                    for v in sql.execute(
                        "SELECT task FROM master_refs WHERE digest=?", (digest,)
                    )
                }
                for task in tasks:
                    self.db.event(sql, task, "quarantined", digest=digest)
            raise Gate("母本内容异常，关联任务已标记，请核查")

    def attach(self, source, dest, i, n, digest, *, origin=None):
        key = dest.parent.name
        if (
            dest.parent.resolve().parent != self.db.sources.resolve()
            or source.resolve().parent.parent != self.db.sources.resolve()
        ):
            raise Gate("母本路径越界")
        with self.lock(digest):
            canonical = self.pool / (digest + "-" + str(n))
            exists = canonical.exists()
            if exists:
                try:
                    self.ensure(key, canonical, n, digest)
                except Gate:
                    if canonical.is_file() and not canonical.is_symlink():
                        canonical.rename(self.pool / (uuid4().hex + ".quarantined"))
                    raise
            else:
                self.ensure(key, source, n, digest)
                os.link(source, canonical)
            os.link(canonical, dest)
            linked = exists or origin is not None
            with self.db.tx() as sql:
                # Legacy sealed tasks have no master_refs yet. Register the
                # original link too, so damage quarantines both ends.
                if origin and os.path.samefile(source, canonical):
                    sql.execute(
                        "INSERT OR IGNORE INTO master_refs VALUES(?,?,?,?,0)",
                        (origin, i, digest, n),
                    )
                sql.execute(
                    "INSERT OR REPLACE INTO master_refs VALUES(?,?,?,?,?)",
                    (key, i, digest, n, int(linked)),
                )
                self.db.event(
                    sql,
                    key,
                    "master_ref",
                    index=i,
                    size=n,
                    digest=digest,
                    linked=linked,
                )

    def stats(self, key):
        with self.db.tx(False) as sql:
            storage = sql.execute("SELECT released,pruned FROM retention WHERE task=?", (key,)).fetchone()
            linked = sql.execute(
                "SELECT COALESCE(SUM(bytes),0) FROM master_refs WHERE task=? AND linked=1",
                (key,),
            ).fetchone()[0]
            public, hits, builds, quarantined = sql.execute(
                """SELECT coalesce(sum(CASE WHEN type='reuse'
                           THEN json_extract(details,'$.public') END),0),
                       count(*) FILTER (WHERE type='probe_hit'),
                       count(*) FILTER (WHERE type IN ('probe_build','probe_rebuild')),
                       count(*) FILTER (WHERE type='quarantined')
                   FROM events WHERE task=?""", (key,)
            ).fetchone()
        return {
            "closed": storage is not None,
            "released": bool(storage and storage["released"] is not None),
            "analysis_expired": bool(storage and storage["pruned"] is not None),
            "linked_bytes": linked,
            "public_bytes_saved": public,
            "probe_hits": hits,
            "probe_builds": builds,
            "engine_hits": 0,
            "quarantined": bool(quarantined),
        }

    def reuse(self, key, first, last, title, *, focus=None):
        # Non-web callers also need serialization with release_task during attachment.
        with self.db.locks[key]:
            return self._reuse(key, first, last, title, focus)

    def _reuse(self, key, first, last, title, focus):
        r = self.db.view(key)
        old = r["plan"]
        status = self.stats(key)
        if status["closed"]:
            raise Gate("原片已进入清理流程，请重新导入素材")
        if (
            not r["sealed"]
            or status["quarantined"]
            or stamp(old["episodes"]) != old["fingerprint"]
            or not old["first"] <= first <= last < old["first"] + len(old["episodes"])
        ):
            raise Gate("仅能复用完整、未隔离的连续集号")
        selected = old["episodes"][first - old["first"] : last - old["first"] + 1]
        plan = draft(title, first, [e["name"] for e in selected], True, "history")
        if focus:
            plan["focus"] = focus
        for e in selected:
            self.ensure(
                key,
                self.db.sources / key / f"{e['episode_index']}.media",
                e["size"],
                e["sha256"],
            )
        task = self.db.add(plan)
        for e, ep in zip(selected, plan["episodes"], strict=True):
            i = e["episode_index"]
            src = self.db.sources / key / f"{i}.media"
            dest = self.db.sources / task / src.name
            self.attach(src, dest, i, e["size"], e["sha256"], origin=key)
            bind_receipt(ep, e)
            ep["original"] = e["original"]
            self.db.record(
                task, "received", index=i, sha256=e["sha256"], size=e["size"]
            )
        sealed = publish(self.db.sources / task, plan, library=self)
        self.db.seal(task, sealed)
        self.db.record(
            task,
            "reuse",
            source_task=key,
            source_fingerprint=old["fingerprint"],
            first=first,
            last=last,
            public=sealed["bytes"] if old["source"] in ("urls", "xlsx") else 0,
        )
        return task
