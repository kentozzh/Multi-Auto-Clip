"""Move a closed desk without changing task receipts or replaying submissions."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from .intake import Gate


def _save(path, data):
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with tmp.open("x", encoding="utf8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _closed(db, old, history):
    """A new machine may inspect completed work, never take over in-flight jobs."""
    with db.tx(False) as con:
        if con.execute("""SELECT 1 FROM mcp_batches WHERE state NOT IN
                ('completed','partial','failed','skipped') LIMIT 1""").fetchone():
            raise Gate("存在未结束的 MCP 批次，请在原部署处理后再迁移")
        for side, binding, status, saved in con.execute("""SELECT a.side,a.binding,a.state,s.bindings
                FROM attempts a LEFT JOIN series s ON s.id=a.task"""):
            if status not in ("done", "rejected", "cancelled"):
                raise Gate("存在未结束或待核实的任务，请在原部署处理后再迁移")
            if (not old or not saved or json.loads(saved).get(side) != binding
                    or not any(b.get(side) == binding for b in [old, *history])):
                raise Gate("历史任务的引擎绑定不一致")
    for path, query in (
        ("auto/data/jobs.sqlite3", """SELECT 1 FROM jobs WHERE status NOT IN
         ('succeeded','processing_failed','rejected_input','no_suitable_clip') LIMIT 1"""),
        ("highlight/jobs/jobs.sqlite3", """SELECT 1 FROM episodes WHERE state NOT IN
         ('completed','partial','failed') LIMIT 1"""),
    ):
        file = db.root / path
        if file.is_file():
            with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as con:
                if con.execute(query).fetchone():
                    raise Gate("存在未结束的原生作业，请先在原部署处理")


def _anchor(home, root):
    # Only the identity function uses the original absolute name. All file I/O,
    # including the engine code and model inventory, stays in the live deployment.
    return Path(root) / "runtime/host13/runtime" / home.name


def plan(db, adapter):
    home = db.root
    marker = home / "portable.json"
    bindfile = home / "bindings.json"
    saved = json.loads(bindfile.read_text("utf8")) if bindfile.exists() else None
    state = json.loads(marker.read_text("utf8")) if marker.exists() else None
    if (not state and saved is None and home.name in ("desk-v1", "desk-v1-cpu")
            and home.parts[-4:-1] == ("runtime", "host13", "runtime")):
        location = str(home.parents[3])
        state = dict(roots=[location], anchor=location, bindings=None, history=[])
    anchor = home
    moved = False
    if state:
        current = str(home.parents[3])
        if (home != _anchor(home, current) or Path(state["roots"][-1]) != Path(current)
                or state["anchor"] not in state["roots"]):
            raise Gate("部署位置未登记，请通过 maac 启动")
        anchor = _anchor(home, state["anchor"])
        moved = Path(state.get("bound_at", state["anchor"])) != Path(current)
        if saved != state["bindings"] and state["bindings"] is not None:
            # A power loss between publishing the marker and bindings is recoverable.
            if not state["history"] or saved != state["history"][-1]:
                raise Gate("工作台绑定与迁移记录不一致")
        if moved:
            _closed(db, saved, state["history"])
    identities = {s: adapter.identity(s, anchor) for s in "ab"}
    if saved is not None and saved != identities:
        if state and saved in state["history"] and state["bindings"] == identities:
            pass  # interrupted commit
        elif moved and saved == state["bindings"]:
            # Hardware contributes to the native fingerprint. Issue fresh identities
            # only for a verified move, never for a mismatch in the same directory.
            state["history"].append(saved)
            state["anchor"] = current
            anchor = home
            identities = {s: adapter.identity(s, home) for s in "ab"}
        else:
            raise Gate("环境已变化，请在原环境恢复旧任务")
    if state:
        state.update(bindings=identities, bound_at=current)
    return identities, anchor, state


def commit(home, bindings, state):
    """Commit only after both workers independently attest the selected identity."""
    for name, value in (("portable.json", state), ("bindings.json", bindings)):
        path = home / name
        if value is not None and (not path.exists() or json.loads(path.read_text("utf8")) != value):
            _save(path, value)


def output_path(home, value):
    """Translate only known project-owned output paths, never an external input."""
    path = Path(value)
    marker = home / "portable.json"
    if not marker.is_file():
        return path
    state = json.loads(marker.read_text("utf8"))
    root = home.parents[3]
    if home != _anchor(home, root) or Path(state["roots"][-1]) != root:
        raise Gate("输出目录与迁移记录不符")
    for old in reversed(state["roots"]):
        base = Path(old) / "output"
        if path.is_relative_to(base):
            rel = path.relative_to(base)
            if ".." in rel.parts or any(":" in part for part in rel.parts):
                raise Gate("历史交付路径无效")
            return root / "output" / rel
    return path
