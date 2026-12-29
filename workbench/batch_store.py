"""Device-local MCP persistence and immutable result pagination."""

import hmac
import json
from base64 import b64decode, urlsafe_b64encode
from binascii import Error as DecodeError
from secrets import token_bytes
from uuid import uuid4

from .intake import stamp

SNAPSHOT_TTL = 86400


class StoreError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


_SCHEMA_V1 = (
    """CREATE TABLE mcp_snapshots(
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
        created REAL NOT NULL, expires REAL,
        parent_id TEXT REFERENCES mcp_snapshots(id))""",
    """CREATE TABLE mcp_batches(
        id TEXT PRIMARY KEY, plan_id TEXT UNIQUE REFERENCES mcp_snapshots(id),
        snapshot_id TEXT NOT NULL REFERENCES mcp_snapshots(id),
        source TEXT NOT NULL, state TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
        created REAL NOT NULL, updated REAL NOT NULL, payload TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TABLE mcp_requests(
        request_id TEXT PRIMARY KEY, name TEXT NOT NULL, digest TEXT NOT NULL,
        batch_id TEXT REFERENCES mcp_batches(id), result TEXT NOT NULL,
        created REAL NOT NULL)""",
    """CREATE TABLE mcp_tasks(
        id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES mcp_batches(id),
        series_id TEXT NOT NULL, state TEXT NOT NULL, fingerprint TEXT,
        revision INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL, updated REAL NOT NULL,
        payload TEXT NOT NULL, UNIQUE(batch_id, series_id))""",
    """CREATE TABLE mcp_operations(
        id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES mcp_tasks(id),
        kind TEXT NOT NULL, state TEXT NOT NULL, work_key TEXT,
        owner_id TEXT REFERENCES mcp_operations(id), revision INTEGER NOT NULL DEFAULT 1,
        created REAL NOT NULL, updated REAL NOT NULL, payload TEXT NOT NULL DEFAULT '{}')""",
    "CREATE INDEX mcp_operations_task ON mcp_operations(task_id)",
    """CREATE TABLE mcp_links(
        task_id TEXT NOT NULL REFERENCES mcp_tasks(id), desk_task TEXT NOT NULL REFERENCES series(id),
        kind TEXT NOT NULL, created REAL NOT NULL, payload TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY(task_id, desk_task))""",
    "CREATE INDEX mcp_links_desk ON mcp_links(desk_task)",
    """CREATE TABLE mcp_issues(
        id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES mcp_tasks(id),
        op_id TEXT REFERENCES mcp_operations(id), code TEXT NOT NULL, state TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL, updated REAL NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}')""",
    "CREATE INDEX mcp_issues_task ON mcp_issues(task_id)",
    """CREATE TABLE mcp_outputs(
        id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES mcp_tasks(id),
        op_id TEXT REFERENCES mcp_operations(id), kind TEXT NOT NULL,
        created REAL NOT NULL, payload TEXT NOT NULL)""",
    "CREATE INDEX mcp_outputs_task ON mcp_outputs(task_id)",
    """CREATE TABLE mcp_reports(
        batch_id TEXT NOT NULL REFERENCES mcp_batches(id), revision INTEGER NOT NULL,
        created REAL NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(batch_id, revision))""",
)


def migrate(con):
    """Apply MCP-only migrations on the caller's write transaction."""
    con.execute("""CREATE TABLE IF NOT EXISTS mcp_meta(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL,
        cursor_key BLOB NOT NULL)""")
    meta = con.execute("SELECT version FROM mcp_meta").fetchone()
    if meta is None:
        for statement in _SCHEMA_V1:
            con.execute(statement)
        con.execute("INSERT INTO mcp_meta VALUES (1,1,?)", (token_bytes(32),))
    elif meta[0] not in (1, 2, 3):
        raise StoreError("SERVICE_UNAVAILABLE")
    if meta is None or meta[0] == 1:
        for statement in _SCHEMA_V2:
            con.execute(statement)
    if meta is None or meta[0] < 3:
        if meta is not None and meta[0] == 2:
            con.execute("DROP VIEW mcp_protected")
        for statement in _SCHEMA_V3:
            con.execute(statement)
        con.execute("UPDATE mcp_meta SET version=3")


_SCHEMA_V2 = (
    """CREATE UNIQUE INDEX mcp_producer ON mcp_operations(work_key)
       WHERE kind IN ('mix','highlights') AND owner_id IS NULL AND work_key IS NOT NULL""",
    "CREATE INDEX mcp_subscribers ON mcp_operations(owner_id) WHERE owner_id IS NOT NULL",
    """CREATE TABLE mcp_holds(
       task_id TEXT PRIMARY KEY REFERENCES mcp_tasks(id))""",
    """INSERT INTO mcp_holds SELECT DISTINCT task_id FROM mcp_links""",
    """CREATE TRIGGER mcp_hold_master AFTER INSERT ON mcp_links WHEN NEW.kind='master'
       BEGIN INSERT OR IGNORE INTO mcp_holds VALUES(NEW.task_id); END""",
    """CREATE TABLE mcp_analysis_holds(
       desk_task TEXT NOT NULL REFERENCES series(id), task_id TEXT NOT NULL REFERENCES mcp_tasks(id),
       PRIMARY KEY(desk_task,task_id))""",
)


_SCHEMA_V3 = (
    # Follow the owner's links dynamically, including children registered after subscription.
    """CREATE VIEW mcp_protected AS
       SELECT l.desk_task,l.task_id FROM mcp_links l JOIN mcp_holds h ON h.task_id=l.task_id
       UNION ALL
       SELECT l.desk_task,s.task_id FROM mcp_links l
       JOIN mcp_operations o ON o.task_id=l.task_id
       JOIN mcp_operations s ON s.owner_id=o.id
       JOIN mcp_holds h ON h.task_id=s.task_id
       WHERE o.kind IN ('mix','highlights')""",
    # A transfer only needs its source through the copy. A queued release can drain
    # once that copy completes, even when the recipient stays ready indefinitely.
    """CREATE VIEW mcp_copying AS
       SELECT l.desk_task FROM mcp_links l JOIN mcp_operations o ON o.task_id=l.task_id
       JOIN mcp_operations s ON s.owner_id=o.id
       WHERE o.kind='transfer' AND l.kind='master'
         AND s.state NOT IN ('completed','failed','cancelled','skipped')""",
)


def _insert_snapshot(con, kind, payload, now, expires, parent_id=None):
    ref = str(uuid4())
    con.execute(
        "INSERT INTO mcp_snapshots(id,kind,payload,created,expires,parent_id) VALUES (?,?,?,?,?,?)",
        (ref, kind, payload, now, expires, parent_id),
    )
    return ref


def save_snapshot(db, kind, payload, now):
    """Persist an expiring JSON object and return its device-local UUID."""
    with db.tx(write=True) as con:
        return _insert_snapshot(con, kind, json.dumps(payload, ensure_ascii=False), now,
                                now + SNAPSHOT_TTL)


def _snapshot_json(con, ref, kind, now):
    row = con.execute("SELECT payload,expires FROM mcp_snapshots WHERE id=? AND kind=?",
                      (ref, kind)).fetchone()
    if row is None or (row[1] is not None and now >= row[1]):
        raise StoreError({"plan": "PLAN_EXPIRED", "page": "CURSOR_EXPIRED"}.get(
            kind, "MANIFEST_EXPIRED"))
    return row[0]


def load_snapshot(db, ref, kind, now, *, con=None):
    """Resolve a typed reference in this database, optionally on an open transaction."""
    if con is not None:
        return json.loads(_snapshot_json(con, ref, kind, now))
    with db.tx(write=False) as reading:
        return json.loads(_snapshot_json(reading, ref, kind, now))


def copy_snapshot(con, ref, kind, now):
    """Freeze a durable copy during acceptance without extending preview validity."""
    return _insert_snapshot(con, kind, _snapshot_json(con, ref, kind, now), now, None, ref)


def link_task(con, task_id, desk_task, kind, now, payload=None):
    """Attach a workbench task registered on the same transaction."""
    con.execute(
        "INSERT INTO mcp_links(task_id,desk_task,kind,created,payload) VALUES (?,?,?,?,?)",
        (task_id, desk_task, kind, now, json.dumps(payload or {}, ensure_ascii=False)),
    )


def bump(con, batch_id, now):
    """Advance the batch's observable revision on the caller's write transaction."""
    row = con.execute(
        "UPDATE mcp_batches SET revision=revision+1,updated=? WHERE id=? RETURNING revision",
        (now, batch_id),
    ).fetchone()
    if row is None:
        raise StoreError("NOT_FOUND")
    return row[0]


def _cursor_parts(cursor):
    if not isinstance(cursor, str) or not cursor.isascii() or len(cursor) > 1024:
        raise StoreError("CURSOR_EXPIRED")
    parts = cursor.split(".")
    if len(parts) != 3 or not 1 <= len(parts[1]) <= 20 or not parts[1].isdecimal():
        raise StoreError("CURSOR_EXPIRED")
    return parts


def cursor_snapshot(cursor):
    """Read the untrusted snapshot reference to locate rows before page verifies the cursor."""
    encoded, _, _ = _cursor_parts(cursor)
    try:
        return b64decode(encoded, altchars=b"-_", validate=True).decode()
    except (DecodeError, UnicodeDecodeError):
        raise StoreError("CURSOR_EXPIRED") from None


def page(rows, args, snapshot, *, db=None):
    """Page ordered, frozen rows. Issuing or accepting a cursor requires db."""
    limit = args.get("limit", 20)
    cursor = args.get("cursor")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 through 100")

    offset = 0
    if cursor is None and len(rows) <= limit:
        return {"items": rows, "next_cursor": None}
    if db is None:
        raise TypeError("db is required for cursor pagination")

    filters = {key: value for key, value in args.items() if key not in {"cursor", "limit"}}
    binding = stamp([snapshot, rows, filters, limit])
    with db.tx(write=False) as con:
        key = con.execute("SELECT cursor_key FROM mcp_meta").fetchone()[0]
    encoded = urlsafe_b64encode(snapshot.encode()).decode()

    def token(position):
        signature = hmac.digest(key, f"{binding}:{position}".encode(), "sha256").hex()
        return f"{encoded}.{position}.{signature}"

    if cursor is not None:
        _, position, _ = _cursor_parts(cursor)
        offset = int(position)
        if not 0 < offset < len(rows) or not hmac.compare_digest(token(offset), cursor):
            raise StoreError("CURSOR_EXPIRED")
    end = offset + limit
    return {"items": rows[offset:end], "next_cursor": token(end) if end < len(rows) else None}
