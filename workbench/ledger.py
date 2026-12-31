"""Append-only attempts and audit events. SQLite claims are committed before network I/O."""

import json
import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing, contextmanager
from uuid import uuid4

from .batch_store import migrate
from .contracts import display_status, identifier, outcome
from .intake import Gate


def pack(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False)


def decode(row):
    r = dict(row)
    for k in ("plan", "choice", "live", "bindings"):
        if r.get(k):
            r[k] = json.loads(r[k])
    return r


def batch_timing(submitted, start, latest):
    """Wall time across parallel branches, using the persisted dispatch timestamps."""
    if start is None or not latest:
        return None
    end = (max(a["finished"] for a in latest)
           if all(a["finished"] is not None for a in latest) else None)
    return dict(started=start, finished=end,
                queue_seconds=max(0, start - submitted) if submitted is not None else None,
                elapsed_seconds=max(0, end - start) if end is not None else None)


class Ledger:
    def __init__(self, root):
        self.root = root
        self.locks = defaultdict(threading.RLock)
        self.retention = None
        self.sources = root / "sources"
        self.sources.mkdir(parents=True, exist_ok=True)
        self.file = root / "control.sqlite3"
        with self.tx() as db:
            schema = """
                CREATE TABLE IF NOT EXISTS series(
                    id TEXT PRIMARY KEY, intake TEXT, created REAL, plan TEXT NOT NULL,
                    sealed INTEGER DEFAULT 0, choice TEXT, bindings TEXT, submitted REAL);
                CREATE TABLE IF NOT EXISTS attempts(
                    id INTEGER PRIMARY KEY, task TEXT REFERENCES series(id), side TEXT, attempt INTEGER,
                    binding TEXT NOT NULL, action TEXT, state TEXT, started REAL, sent REAL, accepted REAL,
                    batch TEXT, why TEXT, live TEXT DEFAULT '{}', checked REAL, first REAL, finished REAL,
                    UNIQUE(task,side,attempt));
                CREATE TABLE IF NOT EXISTS events(
                    task TEXT, moment REAL, type TEXT, details TEXT);
                CREATE INDEX IF NOT EXISTS task_events ON events(task,moment);
                CREATE INDEX IF NOT EXISTS recent_series ON series(created DESC);
                CREATE TABLE IF NOT EXISTS files(
                    attempt_id INTEGER REFERENCES attempts(id), path TEXT, archive TEXT, size INTEGER, sha256 TEXT,
                    PRIMARY KEY(attempt_id,path,archive));
                CREATE TABLE IF NOT EXISTS output_names(
                    side TEXT, job TEXT, variant TEXT, rank INTEGER, name TEXT UNIQUE COLLATE NOCASE,
                    PRIMARY KEY(side,job,variant,rank));
                CREATE TABLE IF NOT EXISTS retention(
                    task TEXT PRIMARY KEY REFERENCES series(id), ended REAL NOT NULL,
                    released REAL, pruned REAL);
                CREATE INDEX IF NOT EXISTS pending_release ON retention(task) WHERE released IS NULL;
                CREATE INDEX IF NOT EXISTS pending_prune ON retention(ended) WHERE pruned IS NULL;
            """
            for statement in schema.strip().rstrip(";").split(";"):
                db.execute(statement)
            migrate(db)

    @contextmanager
    def tx(self, write=True):
        with closing(sqlite3.connect(self.file, timeout=20)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def event(db, key, kind, **details):
        db.execute(
            "INSERT INTO events VALUES (?,?,?,?)",
            (key, time.time(), kind, pack(details)),
        )

    def record(self, key, kind, **details):
        with self.tx() as db:
            self.event(db, key, kind, **details)

    def events(self, key):
        with self.tx(False) as db:
            return [
                {"moment": t, "type": k, "details": json.loads(v)}
                for t, k, v in db.execute(
                    "SELECT moment,type,details FROM events WHERE task=? ORDER BY rowid",
                    (key,),
                )
            ]

    def marks(self, key):
        with self.tx(False) as db:
            return [json.loads(v[0]) for v in db.execute(
                "SELECT details FROM events WHERE task=? AND type='review_mark' ORDER BY rowid",
                (key,),
            )]

    def add(self, plan, intake=None):
        key = uuid4().hex
        (self.sources / key).mkdir()
        with self.tx() as db:
            self.add_in(db, plan, intake, key=key)
        return key

    def add_in(self, db, plan, intake=None, *, key=None, now=None):
        """Register a workbench task on an open transaction, without filesystem I/O."""
        key = key or uuid4().hex
        db.execute(
            "INSERT INTO series(id,intake,created,plan) VALUES (?,?,?,?)",
            (key, intake or key, time.time() if now is None else now, pack(plan)),
        )
        self.event(db, key, "created", source=plan["source"])
        return key

    def seal(self, key, plan):
        with self.tx() as db:
            if (
                db.execute(
                    "UPDATE series SET plan=?,sealed=1 WHERE id=? AND sealed=0",
                    (pack(plan), key),
                ).rowcount
                != 1
            ):
                raise Gate("清单不存在或已封存")
            self.event(db, key, "sealed", fingerprint=plan["fingerprint"])

    def _enqueue(self, db, key, side, attempt, binding, action):
        db.execute(
            """INSERT INTO attempts(task,side,attempt,binding,action,state,started)
            VALUES (?,?,?,?,?,'waiting',?)""",
            (key, side, attempt, binding, action, time.time()),
        )
        self.event(
            db,
            key,
            "waiting",
            side=side,
            attempt=attempt,
            action=action,
            binding=binding,
        )

    def confirm(self, key, fingerprint, choice, bindings):
        with self.tx() as db:
            self.confirm_in(db, key, fingerprint, choice, bindings)

    def confirm_in(self, db, key, fingerprint, choice, bindings):
        """Enqueue on the transaction that also owns any logical operation links."""
        row = self._task(db, key)
        if not row["sealed"] or row["plan"]["fingerprint"] != fingerprint:
            raise Gate("请重新确认最新清单")
        if row["choice"]:
            if row["choice"] != choice or row["bindings"] != bindings:
                raise Gate("任务已提交，设置已锁定")
            return
        if db.execute("SELECT 1 FROM retention WHERE task=?", (key,)).fetchone():
            raise Gate("任务已取消")
        db.execute(
            "UPDATE series SET choice=?,bindings=?,submitted=? WHERE id=?",
            (pack(choice), pack(bindings), time.time(), key),
        )
        for side in choice["sides"]:
            action = "local_render" if side == "b" and row["plan"].get("focus") else "submit"
            self._enqueue(db, key, side, 1, bindings[side], action)

    def redo(self, key, side, attempt, paid, *, native=False):
        if not paid:
            raise Gate("请明确确认该侧可能重复计费")
        with self.tx() as db:
            if db.execute("SELECT 1 FROM mcp_links WHERE desk_task=?", (key,)).fetchone():
                raise Gate("受管任务仅可核对原尝试")
            if db.execute("SELECT 1 FROM retention WHERE task=?", (key,)).fetchone():
                raise Gate("该批次已结束，原片已进入清理流程，请重新导入素材")
            old = db.execute(
                "SELECT * FROM attempts WHERE task=? AND side=? ORDER BY attempt DESC LIMIT 1",
                (key, side),
            ).fetchone()
            if (
                not old
                or old["attempt"] != attempt
                or old["state"] not in ("unknown", "done", "rejected", "isolated")
            ):
                raise Gate("该尝试不可重做或已有新尝试")
            if native and (
                side != "b"
                or not json.loads(old["live"]).get("retryable")
                or not old["batch"]
            ):
                raise Gate("原高光批次不可重试")
            self._enqueue(
                db,
                key,
                side,
                attempt + 1,
                old["binding"],
                "retry" if native else "force",
            )

    @staticmethod
    def _sync_operation(db, key, aid):
        if db.execute("SELECT 1 FROM mcp_links WHERE desk_task=?", (key,)).fetchone():
            from .batch_dispatch import sync_attempt
            sync_attempt(db, key, aid, time.time())

    @staticmethod
    def _held(db, aid):
        return db.execute("""SELECT 1 FROM mcp_issues i JOIN mcp_operations o ON o.id=i.op_id
            WHERE i.state='open' AND i.code='ADMISSION_BLOCKED'
            AND json_extract(o.payload,'$.attempt_id')=?""", (aid,)).fetchone()

    def claim(self, aid):
        with self.tx() as db:
            if self._held(db, aid):
                return False
            if not db.execute(
                """UPDATE attempts SET state='sending',why=NULL,sent=?
                WHERE id=? AND state IN ('waiting','delayed','resource','blocked')
                    AND batch IS NULL AND sent IS NULL""",
                (time.time(), aid),
            ).rowcount:
                return False
            key = db.execute("SELECT task FROM attempts WHERE id=?", (aid,)).fetchone()[
                0
            ]
            self.event(db, key, "sending", id=aid)
            self._sync_operation(db, key, aid)
            return True

    def update(self, aid, state, *, batch=None, why=None, live=None, expect=None):
        now = time.time()
        with self.tx() as db:
            row = decode(
                db.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
            )
            if expect and row["state"] != expect:
                return False
            if row["state"] == "blocked" and self._held(db, aid):
                return False
            if batch and row["batch"] and row["batch"] != batch:
                raise Gate("批次号已锁定")
            if batch:
                identifier(batch)
                if db.execute("SELECT 1 FROM mcp_links WHERE desk_task=?", (row["task"],)).fetchone():
                    if db.execute("SELECT 1 FROM attempts WHERE side=? AND batch=? AND id<>?",
                                  (row["side"], batch, aid)).fetchone():
                        raise Gate("原作业已归属其他尝试")
            if state == "active" and not (batch or row["batch"]):
                raise Gate("缺少批次号")
            if (
                row["state"] != state
                or row["why"] != why
                or (live and live.get("ready") != row["live"].get("ready"))
            ):
                self.event(
                    db,
                    row["task"],
                    state,
                    id=aid,
                    why=why,
                    batch=batch or row["batch"],
                    ready=(live or {}).get("ready"),
                )
            db.execute(
                """UPDATE attempts SET state=?,batch=COALESCE(batch,?),why=?,live=COALESCE(?,live),
                accepted=COALESCE(accepted,?),checked=COALESCE(?,checked),first=COALESCE(first,?),
                finished=COALESCE(finished,?) WHERE id=?""",
                (
                    state,
                    batch,
                    why,
                    pack(live) if live is not None else None,
                    now if batch else None,
                    now if live is not None else None,
                    now if live and live["ready"] else None,
                    now if state in ("done", "rejected", "cancelled") else None,
                    aid,
                ),
            )
            if state != row["state"] or why != row["why"] or (live and live != row["live"]):
                self._sync_operation(db, row["task"], aid)
            ended = state in ("done", "rejected", "cancelled") and state != row["state"]
            if self.retention and ended:
                self.retention.schedule(db, row["task"])
        if self.retention and ended:
            self.retention.wake.set()
        return True

    def recover(self):
        # Call only while holding the coordinator's process lock.
        with self.tx() as db:
            if not getattr(self, "_transfers_checked", False):
                from .batch_recovery import interrupted_transfers
                interrupted_transfers(db, time.time())
            for row in db.execute(
                "SELECT task,id,action FROM attempts WHERE state='sending'"
            ).fetchall():
                local = row["action"] == "local_render"
                state = "rejected" if local else "unknown"
                why = "本地渲染中断，请从原任务重新选择" if local else "提交中断，仅可对账"
                self.event(db, row["task"], state, id=row["id"])
                db.execute("UPDATE attempts SET state=?,why=?,finished=? WHERE id=?",
                           (state, why, time.time() if local else None, row["id"]))
                self._sync_operation(db, row["task"], row["id"])
                if self.retention and local:
                    self.retention.schedule(db, row["task"])
        self._transfers_checked = True
        if self.retention:
            self.retention.wake.set()

    @staticmethod
    def _task(db, key):
        row = db.execute("SELECT * FROM series WHERE id=?", (key,)).fetchone()
        if not row:
            raise Gate("任务不存在")
        return decode(row)

    def view(self, key):
        with self.tx(False) as db:
            r = self._task(db, key)
            attempts = [
                decode(a)
                for a in db.execute(
                    "SELECT * FROM attempts WHERE task=? ORDER BY id", (key,)
                )
            ]
        latest = list({a["side"]: a for a in attempts}.values())
        first_sent = min((a["sent"] for a in attempts if a["sent"] is not None), default=None)
        return dict(
            r,
            attempts=attempts,
            latest=latest,
            timing=batch_timing(r["submitted"], first_sent, latest),
            status=outcome(latest) if r["sealed"] else "待补素材",
        )

    def summaries(self, page=None, limit=20, q=""):
        """Read only list fields in one snapshot. The launcher needs all rows."""
        if (page is not None and not 1 <= page <= 2**31) or not 1 <= limit <= 100:
            raise Gate("页码或每页数量无效")
        # Unsubmitted drafts in retention have been cancelled, even if a file is locked.
        query = "WHERE (submitted IS NOT NULL OR NOT EXISTS (SELECT 1 FROM retention WHERE task=series.id))"
        if q:
            query += " AND instr(lower(json_extract(plan,'$.title')),lower(?))"
        params = (q,) if q else ()
        with self.tx(False) as db:
            total = db.execute("SELECT count(*) FROM series " + query, params).fetchone()[0]
            rows = db.execute(f"""
                WITH recent AS (
                    SELECT id, created, sealed, submitted, json_extract(plan,'$.title') title,
                        (SELECT min(sent) FROM attempts WHERE task=series.id) first_sent,
                        json_extract(plan,'$.first') first, json_array_length(plan,'$.episodes') n,
                        rowid AS seq FROM series {query}
                    ORDER BY created DESC, rowid DESC LIMIT ? OFFSET ?
                )
                SELECT r.*, a.side, a.state, a.finished, a.first AS first_ready, json_extract(a.live,
                    '$.ready','$.partial','$.empty','$.errors','$.native','$.expected',
                    '$.selected','$.target') AS stats
                FROM recent r LEFT JOIN attempts a ON a.task=r.id
                    AND a.attempt=(SELECT max(attempt) FROM attempts
                                   WHERE task=r.id AND side=a.side)
                ORDER BY r.created DESC, r.seq DESC, a.side
            """, (*params, limit if page else -1, (page-1)*limit if page else 0))
            result = {}
            for row in rows:
                item = result.setdefault(row["id"], {
                    "id": row["id"], "title": row["title"], "first": row["first"],
                    "count": row["n"], "created": row["created"], "ready": 0,
                    "sides": {}, "sealed": bool(row["sealed"]), "latest": [],
                    "submitted": row["submitted"], "first_sent": row["first_sent"],
                })
                if row["side"]:
                    ready, partial, empty, errors, native, expected, selected, target = json.loads(row["stats"])
                    live = dict(ready=ready, partial=partial is None or partial,
                                native=native, expected=expected, selected=selected, target=target,
                                empty=empty, errors=errors)
                    item["latest"].append(dict(side=row["side"], state=row["state"], first=row["first_ready"], live=live,
                                               finished=row["finished"]))
                    item["ready"] += ready or 0
                    item["sides"][row["side"]] = row["state"]
            for item in result.values():
                latest = item.pop("latest")
                item["timing"] = batch_timing(item.pop("submitted"), item.pop("first_sent"), latest)
                item["status"] = outcome(latest) if item["sealed"] else "待补素材"
                item["display_status"] = display_status(item["status"], latest)
            items = list(result.values())
            if page is None:
                return items
            active = db.execute("""SELECT EXISTS(SELECT 1 FROM attempts AS a
                WHERE state IN ('waiting','active','paused','blocked','resource','delayed','sending')
                AND attempt=(SELECT max(attempt) FROM attempts WHERE task=a.task AND side=a.side))"""
            ).fetchone()[0]
            return dict(items=items, total=total, active=bool(active))

    def schedule(self):
        """Read only current, unfinished sides, in the same FIFO order as keys()."""
        with self.tx(False) as db:
            tasks = {}
            heads = {}
            for row in db.execute("""
                SELECT a.task, a.id, a.side, a.state, a.why, json_extract(s.choice,'$.mode') mode,
                       json_extract(s.plan,'$.managed.task_id') owner
                FROM series s JOIN attempts a ON a.task=s.id
                WHERE a.state IN ('waiting','active','paused','blocked','resource',
                                  'delayed','unknown','isolated','sending')
                  AND a.attempt=(SELECT max(attempt) FROM attempts
                                 WHERE task=a.task AND side=a.side)
                ORDER BY s.created, s.rowid, a.id
            """):
                # One native child at a time per managed series, including multi-engine desks.
                # Always expose in-flight work for polling and occupancy after recovery.
                owner = row["owner"]
                if (owner and heads.setdefault(owner, row["task"]) != row["task"]
                        and row["state"] in ("waiting", "delayed", "resource", "blocked")):
                    continue
                tasks.setdefault(row["task"], []).append(row)
            return tasks

    def keys(self, active=False):
        if active:
            return list(self.schedule())
        with self.tx(False) as db:
            return [r[0] for r in db.execute("SELECT id FROM series ORDER BY created, rowid")]
