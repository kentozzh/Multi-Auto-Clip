"""One anonymous provider group per trial deployment. No request payloads enter this module."""

import asyncio
import json
import re
import sqlite3
import time
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass
from uuid import uuid4


class Denied(RuntimeError):
    pass


def validate(cfg):
    if not isinstance(cfg, dict) or not {"group", "limit", "wait_ms"} <= cfg.keys() <= {
        "group",
        "limit",
        "wait_ms",
        "rpm",
        "tpm",
        "bound",
    }:
        raise ValueError("Invalid trial capacity")
    if not isinstance(cfg["group"], str) or not re.fullmatch(
        "[a-z0-9]{1,24}", cfg["group"]
    ):
        raise ValueError("Anonymous group required")
    if (
        any(
            type(v) is not int or not 0 < v <= 10**9
            for k, v in cfg.items()
            if k != "group"
        )
        or cfg["wait_ms"] > 60000
    ):
        raise ValueError("Invalid trial limits")
    if "bound" in cfg and cfg["bound"] > cfg.get("tpm", 0):
        raise ValueError("Invalid token reservation")
    return dict(cfg)


def settings(home):
    path = home / "quota.json"
    if not path.exists():
        return None
    if (
        not home.name.startswith("desk-trial")
        or path.resolve().parent != home.resolve()
    ):
        raise ValueError("Quota trials require an isolated deployment")
    return validate(json.loads(path.read_text(encoding="utf-8-sig")))


@dataclass
class Ticket:
    id: str
    tokens: int | None = None


class Quota:
    def __init__(self, home, cfg, *, create=False, clock=time.time):
        self.cfg = validate(cfg)
        self.clock = clock
        self.path = home / "quota.sqlite3"
        self.fault = home / "quota.fault"
        self.policy = json.dumps(self.cfg, sort_keys=True)
        if self.path.resolve().parent != home.resolve():
            raise Denied("Invalid quota path")
        if create and not self.path.exists():
            with closing(sqlite3.connect(self.path)) as db:
                db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE policy(value TEXT, suspended INTEGER);
                CREATE TABLE tickets(id TEXT PRIMARY KEY, side TEXT, stage TEXT, state TEXT,
                    created REAL, deadline REAL, started REAL, finished REAL, reserved INTEGER, tokens INTEGER);
                CREATE INDEX stages ON tickets(state,side,deadline);
                CREATE INDEX recent ON tickets(started);
                """)
                db.execute("INSERT INTO policy VALUES(?,0)", (self.policy,))
                db.commit()
        with self.tx() as db:
            if (
                create
                and db.execute("SELECT 1 FROM tickets WHERE state='active'").fetchone()
            ):
                raise Denied("Verify outstanding provider calls before restart")

    @contextmanager
    def tx(self, closing_ticket=False):
        try:
            uri = self.path.resolve().as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT value,suspended FROM policy").fetchone()
                if (
                    not row
                    or row[0] != self.policy
                    or (not closing_ticket and (row[1] or self.fault.exists()))
                ):
                    raise Denied("Quota policy suspended or changed")
                yield db
        except (sqlite3.Error, OSError) as exc:
            raise Denied("Quota unavailable") from exc

    def healthy(self):
        try:
            with self.tx() as db:
                db.execute("SELECT 1 FROM tickets LIMIT 1")
            return True
        except Denied:
            return False

    def enqueue(self, side, stage, remaining=None):
        if side not in ("a", "b") or stage not in (
            "planning",
            "window",
            "review",
            "ranking",
        ):
            raise ValueError("Unknown stage")
        now = self.clock()
        wait = self.cfg["wait_ms"] / 1000
        if remaining is not None:
            wait = min(wait, remaining - 0.02)
        if wait <= 0:
            raise Denied("Insufficient time")
        t = Ticket(uuid4().hex)
        with self.tx() as db:
            db.execute(
                "INSERT INTO tickets(id,side,stage,state,created,deadline,reserved) VALUES(?,?,?,'waiting',?,?,?)",
                (t.id, side, stage, now, now + wait, self.cfg.get("bound", 0)),
            )
        return t

    def acquire(self, t):
        with self.tx() as db:
            now = self.clock()
            db.execute(
                "UPDATE tickets SET state='expired',finished=? WHERE state='waiting' AND deadline<=?",
                (now, now),
            )
            if not db.execute(
                "SELECT 1 FROM tickets WHERE id=? AND state='waiting'", (t.id,)
            ).fetchone():
                raise Denied("Quota wait expired")
            active = db.execute(
                "SELECT count(*) FROM tickets WHERE state='active'"
            ).fetchone()[0]
            if active >= self.cfg["limit"]:
                return False
            last = db.execute(
                "SELECT side FROM tickets WHERE started IS NOT NULL ORDER BY started DESC, rowid DESC LIMIT 1"
            ).fetchone()
            first = db.execute(
                """SELECT id FROM tickets WHERE state='waiting'
                ORDER BY side=?,deadline,rowid LIMIT 1""",
                (last[0] if last else "",),
            ).fetchone()
            if first[0] != t.id:
                return False
            count, tokens = db.execute(
                """SELECT count(*),coalesce(sum(coalesce(tokens,reserved)),0)
                FROM tickets WHERE started>?""",
                (now - 60,),
            ).fetchone()
            if "rpm" in self.cfg and count >= self.cfg["rpm"]:
                return False
            if "bound" in self.cfg and tokens + self.cfg["bound"] > self.cfg["tpm"]:
                return False
            db.execute(
                "UPDATE tickets SET state='active',started=? WHERE id=?", (now, t.id)
            )
            return True

    def finish(self, t):
        tokens = (
            t.tokens if type(t.tokens) is int and 0 <= t.tokens <= 2**63 - 1 else None
        )
        try:
            with self.tx(closing_ticket=True) as db:
                db.execute(
                    """UPDATE tickets SET state=CASE WHEN started IS NULL THEN
                    CASE WHEN deadline<=? THEN 'expired' ELSE 'cancelled' END ELSE 'closed' END,
                    finished=?,tokens=? WHERE id=? AND state IN ('active','waiting')""",
                    (self.clock(), self.clock(), tokens, t.id),
                )
                if (
                    "bound" in self.cfg
                    and tokens is not None
                    and tokens > self.cfg["bound"]
                ):
                    db.execute("UPDATE policy SET suspended=1")
        except Denied:
            # Preserve the original reply or exception. Never turn accounting failure into a retry.
            try:
                self.fault.touch()
            except OSError:
                pass

    @contextmanager
    def hold(self, side, stage, remaining=None):
        t = self.enqueue(side, stage, remaining)
        try:
            while not self.acquire(t):
                time.sleep(0.025)
            yield t
        finally:
            self.finish(t)

    @asynccontextmanager
    async def ahold(self, side, stage, remaining):
        t = self.enqueue(side, stage, remaining)
        try:
            while not self.acquire(t):
                await asyncio.sleep(0.025)
            yield t
        finally:
            self.finish(t)
