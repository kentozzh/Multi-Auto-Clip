"""Verify native receipts in the runner. Queries only read the resulting snapshots."""

import json
import sqlite3
import time
from collections import defaultdict
from types import SimpleNamespace
from uuid import uuid4

from . import delivery, selection
from .batch_claims import homes
from .batch_history import find_many
from .batch_retry import record_issue_in
from .batch_store import SNAPSHOT_TTL, StoreError, bump, cursor_snapshot, page
from .contracts import check
from .control import Coordinator
from .ledger import Ledger, decode, pack
from .output import output_root
from .portable import output_path
from .progress import metrics


_INVALID = (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, RuntimeError, sqlite3.Error)
_ACTIVE = {"running", "verifying", "blocked"}
_TERMINAL = {"completed", "failed", "partial", "skipped", "cancelled"}


def _operations(con, task):
    return con.execute("""SELECT o.*,p.state owner_state,p.payload owner_data,p.revision owner_revision,
            a.state web_state FROM mcp_operations o
        LEFT JOIN mcp_operations p ON p.id=o.owner_id
        LEFT JOIN attempts a ON a.id=json_extract(o.payload,'$.origin.attempt_id')
        WHERE o.task_id=? AND o.kind IN ('mix','highlights') ORDER BY o.rowid""", (task,)).fetchall()


def _pending(op, data):
    if op["owner_id"]:
        return op["owner_state"] not in _TERMINAL
    if data["action"] == "follow":
        return op["web_state"] not in ("done", "rejected", "cancelled")
    return data["action"] == "produce" and op["state"] not in _TERMINAL | {"verifying"}


def _native(db, cache, data):
    """One unit of an owned attempt or a local subscription. Never poll or dispatch."""
    origin, unit = data["origin"], data["unit"]
    key, aid = origin["desk_task"], origin["attempt_id"]
    if key not in cache:
        cache[key] = db.view(key)
    row = cache[key]
    a, = [a for a in row["attempts"] if a["id"] == aid]
    mix = unit["kind"] == "mix"
    check(a["state"] == "done" and a["side"] == ("a" if mix else "b")
          and a["batch"] and origin.get("batch") in (None, a["batch"]))
    origin["batch"] = a["batch"]
    live = a["live"]
    if mix:
        label = f"{unit['first']}–{unit['last']}"
        item, = [i for i in live["items"] if i["label"] == label]
        check(item["variant"] == "enhanced")
        job = item["job"]
        items = [] if item["status"] == "no_suitable_clip" else [item]
    else:
        job = live["job"]
        count = live["selected"]
        check(live["target"] == unit["target"] and 0 <= count <= unit["target"])
        items = [i for i in live["items"] if i["variant"] in unit["variants"]]
        check(len(items) == count * len(unit["variants"]) and all(i["job"] == job for i in items)
              and {(i["variant"], i["label"]) for i in items}
              == {(v, str(n+1)) for v in unit["variants"] for n in range(count)})
        if not items and (not live["empty"] or live["errors"] or live["native"] == "failed"):
            return [], "PRODUCTION_FAILED"
    origin["job"] = job
    if data["action"] == "follow":
        if "metrics" not in a:
            a["metrics"] = metrics(a)
        cost = a["metrics"]["jobs"][job] if mix else a["metrics"]
        origin["historical_cost"] = dict(estimated_cny=cost["cny"], calls=cost["calls"],
                                         partial=cost["partial"])
    if not items:
        return [], "NO_SUITABLE_CLIP"
    files = []
    for i in items:
        success = i["status"] == ("succeeded" if mix else "ready")
        file = dict(job=job, variant=i["variant"], label=i["label"], produced=success)
        if success:
            try:
                path, digest, stat = delivery.verified(db, output_root(db.root), row, a, i)
                check(stat[2] > 0 and delivery.identity(path) == stat)
                file.update(path=str(path), size=stat[2], sha256=digest, address=i["path"])
            except _INVALID:
                file["reason"] = "DELIVERY_MISSING"
        else:
            file["reason"] = "PRODUCTION_FAILED"
        files.append(file)
    reason = "PRODUCTION_FAILED" if any(not i["produced"] for i in files) else None
    if not mix and (live["native"] in ("partial", "failed") or live.get("issues")):
        reason = "PRODUCTION_FAILED"
    return files, reason


def _history(c, master, reuse):
    if not reuse:
        return
    plan = dict(c.db.view(master)["plan"], device=c.device, bindings=c.bindings)
    checks = find_many(homes(c), plan, [data["unit"] for data in reuse])
    for data, hit in zip(reuse, checks, strict=True):
        origin = data["origin"]
        files = origin["files"]
        keys = ("device", "desk_task", "attempt_id", "batch", "files", "empty")
        matched = (hit["action"] == "reuse" and all(hit.get(k) == origin.get(k) for k in keys)
                   and (files or hit.get("job") == origin.get("job")))
        if files:
            origin["job"] = files[0]["job"]
        if not matched:
            yield data, [dict(variant=i["variant"], label=i["label"], job=i["job"],
                              produced=True, reason="DELIVERY_MISSING") for i in files], "DELIVERY_MISSING"
        else:
            yield data, files, "NO_SUITABLE_CLIP" if not files else None


def _verify(c, master, ready):
    cache = {}
    history = []
    for data in ready:
        if data["action"] == "reuse":
            history.append(data)
            continue
        if data["action"] == "follow" and data.pop("rejected", False):
            yield data, [], "PRODUCTION_FAILED"
            continue
        try:
            files, reason = _native(c.db, cache, data)
        except _INVALID:
            files, reason = [], "DELIVERY_MISSING"
        if data["origin"]["source"] == "web" and reason in (None, "NO_SUITABLE_CLIP"):
            # An active web job may have had no receipt when claimed. Once archived,
            # recheck ownership across both devices by the same rules as history.
            for file in files:
                file.pop("produced")
            data["origin"].update(files=files, empty=not files)
            history.append(data)
        else:
            yield data, files, reason
    yield from _history(c, master, history)


def _output(task, data, file, previous):
    unit, origin = data["unit"], data["origin"]
    mix = unit["kind"] == "mix"
    variant = "mix" if mix else file["variant"]
    rank = None if mix else int(file["label"])
    key = (data["id"], variant, rank)
    return dict(output_id=previous.get(key) or str(uuid4()), op_id=data["id"], task_id=task["id"],
                title=task["title"], action=data["action"], device=origin["device"],
                source=origin["source"], desk_task=origin["desk_task"], attempt_id=origin["attempt_id"],
                batch=origin["batch"], job=file["job"], first=unit["first"], last=unit["last"],
                variant=variant, rank=rank, label=file["label"], path=file.get("path"),
                size=file.get("size"), sha256=file.get("sha256"), verified=bool(file.get("sha256")),
                selected=False, reason=file.get("reason"))


def _evidence(home, desk, aid, variant):
    with selection.reader(home / "control.sqlite3") as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")
        if con.execute("SELECT 1 FROM retention WHERE task=? AND pruned IS NOT NULL", (desk,)).fetchone():
            raise StoreError("ANALYSIS_EXPIRED")
        row = Ledger._task(con, desk)
        attempt = decode(con.execute("SELECT * FROM attempts WHERE task=? AND id=?", (desk, aid)).fetchone())
        marks = [json.loads(r[0]) for r in con.execute(
            "SELECT details FROM events WHERE task=? AND type='review_mark'", (desk,))]
    native = "enhanced" if variant == "mix" else variant
    attempt["live"]["items"] = [i for i in attempt["live"]["items"] if i["variant"] == native]
    row["latest"] = [attempt]
    return {(i["job"], i["label"]): i for i in selection.candidates_from(home, row, marks)}


def _ranking(paths, rows, count, *, snapshot=False):
    pool, reasons, evidence = [], {}, {}
    for row in rows:
        ref = row["output_id"]
        key = (paths[row["device"]], row["desk_task"], row["attempt_id"], row["variant"])
        if key not in evidence:
            try:
                evidence[key] = _evidence(*key)
            except StoreError:
                if not snapshot:
                    raise
                evidence[key] = None
            except _INVALID:
                evidence[key] = {}
        i = (evidence[key] or {}).get((row["job"], row["label"]))
        reason = row["reason"]
        if not reason and not snapshot and not delivery.matches_receipt(
                key[0], row["path"], row["size"], row["sha256"]):
            reason = "DELIVERY_MISSING"
        if not reason:
            if evidence[key] is None:
                reason = "ANALYSIS_EXPIRED"
            elif not i or i["score"] is None or not i["spans"] or i["sha"] != row["sha256"]:
                reason = "NO_EVIDENCE"
            elif i["marks"]:
                reason = "REVIEW_MARK"
        reasons[ref] = reason
        pool.append(dict(ref=ref, job=row["job"], label=row["label"],
                         order=(row["first"], row["last"], row["rank"] or 0, row["job"]),
                         side="a" if row["variant"] == "mix" else "b",
                         version=row["variant"], marks=0, sha=row["sha256"],
                         spans=[] if reason else i["spans"], score=None if reason else i["score"]))
    ranked = selection.rank_all(pool, count)
    picks = {ref: n for n, ref in enumerate(ranked["picks"], 1)}
    return [dict(output_id=i["ref"], recommended=i["ref"] in picks, rank=picks.get(i["ref"]),
                 score=i["score"], similar=i.get("similar"), overlap=i.get("overlap"),
                 reason=None if i["ref"] in picks else reasons[i["ref"]] or i.get("reason", "LIMIT"))
            for i in ranked["items"]]


def _summary(task, rows, states, reasons):
    mix = task["options"]["mix"]
    targets = dict(task["options"]["highlights"]["per_variant"])
    if mix["mode"] != "off":
        targets["mix"] = mix.get("count")
    verified = [r for r in rows if r["verified"]]
    counts = {v: sum(r["variant"] == v for r in verified) for v in targets}
    selected = sorted((r for r in rows if r["selected"]), key=lambda r: r["selection"]["rank"])
    shortfall = {v: max(0, (n or 0) - (len(selected) if v == "mix" and mix["selection_target"]
                                      else counts[v])) for v, n in targets.items()}
    if not verified:
        state = "skipped" if states == {"skipped"} else "failed"
    elif task["skip_reasons"] or states & {"partial", "failed", "skipped", "cancelled"} or any(shortfall.values()):
        state = "partial"
    else:
        state = "completed"
    return state, dict(verified=len(verified), by_variant=counts, selected=len(selected),
                       selected_refs=[r["output_id"] for r in selected], shortfall=shortfall,
                       reused=sum(r["action"] != "produce" for r in verified),
                       empty=reasons.count("NO_SUITABLE_CLIP"))


def _ready(ops, final):
    ready = []
    for op in ops:
        data = json.loads(op["payload"])
        if _pending(op, data) or data["action"] == "conflict":
            continue
        if op["state"] != "verifying":
            if "delivery" in data and not final:
                continue
            # A partial operation still owns valid files that can change before settlement.
            if op["state"] in ("failed", "cancelled"):
                continue
        if op["owner_id"]:
            data["origin"].update(json.loads(op["owner_data"])["origin"])
            data["rejected"] = op["owner_state"] in ("failed", "cancelled") and not data["origin"].get("batch")
        elif data["action"] == "follow":
            data["rejected"] = op["web_state"] in ("rejected", "cancelled")
        ready.append(dict(data, id=op["id"]))
    return ready


def _collect(c, task, master, ready, ops, prior):
    previous = {(r["op_id"], r["variant"], r["rank"]): r["output_id"] for r in prior}
    changes = {}
    grouped = defaultdict(list)
    for data, files, reason in _verify(c, master, ready):
        key = data["id"]
        rows = grouped[key] = [_output(task, data, f, previous) for f in files]
        verified = sum(r["verified"] for r in rows)
        if any(r["reason"] == "DELIVERY_MISSING" for r in rows):
            reason = "DELIVERY_MISSING"
        if reason and reason != "NO_SUITABLE_CLIP":
            state = "partial" if verified else "failed"
        else:
            state = "completed" if data["action"] == "produce" else "reused"
        data["delivery"] = dict(verified=verified, produced=sum(f.get("produced", True) for f in files),
                                reason=reason)
        changes[key] = (state, data)
    refreshed = {r["output_id"] for group in grouped.values() for r in group}
    for row in prior:
        if row["op_id"] not in changes:
            grouped[row["op_id"]].append(row)
        elif row["output_id"] not in refreshed:
            # Loss of a previously readable manifest must not leave stale success rows.
            row.update(verified=False, selected=False, reason="DELIVERY_MISSING")
            grouped[row["op_id"]].append(row)
    return changes, [row for op in ops for row in grouped[op["id"]]]


def _select(c, task, rows):
    count = task["options"]["mix"]["selection_target"]
    if count:
        mixed = [r for r in rows if r["variant"] == "mix"]
        by_id = {r["output_id"]: r for r in mixed}
        for item in _ranking(homes(c), mixed, count, snapshot=True):
            by_id[item["output_id"]].update(selected=item["recommended"], selection=item)


def verify_outputs(c: Coordinator, task_id: str, now: float) -> dict:
    """Persist finished units even while siblings run. Only settle after all subscriptions resolve."""
    db = c.db
    with db.locks[task_id], db.locks["mcp-analysis"]:
        with db.tx(False) as con:
            current = con.execute("""SELECT t.*,b.payload config,l.desk_task master
                FROM mcp_tasks t JOIN mcp_batches b ON b.id=t.batch_id
                LEFT JOIN mcp_links l ON l.task_id=t.id AND l.kind='master' WHERE t.id=?""",
                                  (task_id,)).fetchone()
            if not current:
                raise StoreError("NOT_FOUND")
            state = current["state"]
            idle = dict(changed=False, state=state)
            if state not in _ACTIVE:
                return idle
            config = json.loads(current["config"])
            if config["device"] != c.device or config["bindings"] != c.bindings:
                raise StoreError("DEVICE_MISMATCH")
            ops = _operations(con, task_id)
            final = state == "verifying" and not any(_pending(o, json.loads(o["payload"])) for o in ops)
            ready = _ready(ops, final)
            if not ops or not (ready or final):
                return idle
            prior = [json.loads(r[0]) for r in con.execute(
                "SELECT payload FROM mcp_outputs WHERE task_id=? ORDER BY rowid", (task_id,))]
        task = json.loads(current["payload"])
        changes, rows = _collect(c, dict(task, id=task_id), current["master"], ready, ops, prior)
        if final:
            _select(c, task, rows)
            results = [changes.get(o["id"]) or (o["state"], json.loads(o["payload"])) for o in ops]
            state, task["delivery"] = _summary(task, rows, {s for s, _ in results},
                                               [d.get("delivery", {}).get("reason") for _, d in results])
        with db.tx() as con:
            if _operations(con, task_id) != ops:
                return idle
            if not con.execute("""UPDATE mcp_tasks SET payload=?,state=?,revision=revision+1,updated=?
                    WHERE id=? AND revision=?""", (pack(task), state, now, task_id, current["revision"])).rowcount:
                return idle
            partial = {o["id"] for o in ops if o["state"] == "partial"}
            for key, (op_state, data) in changes.items():
                data.pop("id")
                con.execute("""UPDATE mcp_operations SET payload=?,state=?,updated=?,revision=revision+1,
                        work_key=CASE WHEN ?='completed' THEN NULL ELSE work_key END WHERE id=?""",
                            (pack(data), op_state, now, op_state, key))
                if data["delivery"]["reason"] == "DELIVERY_MISSING":
                    record_issue_in(con, key, "DELIVERY_MISSING", ["recheck_delivery"], now)
                elif key in partial:
                    con.execute("""UPDATE mcp_issues SET state='resolved',updated=?,revision=revision+1,
                            payload=json_set(payload,'$.actions',json('[]'))
                        WHERE op_id=? AND state='open' AND code='DELIVERY_MISSING'""", (now, key))
            con.executemany("""INSERT INTO mcp_outputs(id,task_id,op_id,kind,created,payload)
                VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload""",
                            [(r["output_id"], task_id, r["op_id"], r["variant"], now, pack(r)) for r in rows])
            bump(con, current["batch_id"], now)
        return dict(state=state, changed=True)


def _read(db, scope, variant, selected):
    by_task = "task_id" in scope
    with db.tx(False) as con:
        exists = con.execute("SELECT 1 FROM mcp_tasks WHERE id=?" if by_task else
                             "SELECT 1 FROM mcp_batches WHERE id=?", (next(iter(scope.values())),)).fetchone()
        if not exists:
            raise StoreError("NOT_FOUND")
        result = con.execute("""SELECT o.payload,json_extract(b.payload,'$.device') device FROM mcp_outputs o
            JOIN mcp_tasks t ON o.task_id=t.id JOIN mcp_batches b ON t.batch_id=b.id
            WHERE (t.id=? OR b.id=?) AND (? IS NULL OR o.kind=?)
              AND (?=0 OR json_extract(o.payload,'$.selected')=1)
            ORDER BY t.rowid, CASE WHEN ? THEN json_extract(o.payload,'$.selection.rank') END, o.rowid""",
                             (scope.get("task_id"), scope.get("batch_id"), variant, variant, selected, selected))
        records = [(json.loads(r["payload"]), r["device"]) for r in result]
    for row, _ in records:
        if row.get("path"):
            row["path"] = str(output_path(db.root, row["path"]))
    return records


def _page(db, name, args, rows):
    # The signed cursor binds all ordered rows. Expire changed data instead of mutating a read session.
    now = int(time.time())
    ref = cursor_snapshot(args["cursor"]) if args.get("cursor") else str(now)
    if not ref.isascii() or not ref.isdigit() or not 0 <= now - int(ref) < SNAPSHOT_TTL:
        raise StoreError("CURSOR_EXPIRED")
    return page(rows, dict(args, tool=name), ref, db=db)


def list_outputs(db: Ledger, args: dict) -> dict:
    records = _read(db, args["scope"], args.get("variant"), args.get("selected_only", False))
    internal = {"desk_task", "attempt_id", "batch", "job", "op_id"}
    rows = [{k: v for k, v in row.items() if k not in internal} for row, _ in records]
    return _page(db, "list_outputs", args, rows)


def recommend_outputs(db: Ledger, args: dict) -> dict:
    with db.locks["mcp-analysis"]:
        records = _read(db, {"task_id": args["task_id"]}, args["variant"], False)
        rows = []
        if records:
            paths = homes(SimpleNamespace(db=db, device=records[0][1]))
            rows = _ranking(paths, [r for r, _ in records], args["count"])
    shortfall = args["count"] - sum(r["recommended"] for r in rows)
    return dict(_page(db, "recommend_outputs", args, rows), shortfall=shortfall)
