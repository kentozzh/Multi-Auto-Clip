"""Accept production instructions and persist their receipts before any engine work."""

import json
from uuid import uuid4

from .batch_plan import prepare_series
from .batch_store import StoreError, bump, copy_snapshot, load_snapshot
from .control import Coordinator
from .intake import stamp
from .mcp_contract import RetryPolicy, validate_call


def _pack(data):
    return json.dumps(data, ensure_ascii=False)


def _check_device(c, payload):
    if payload["device"] != c.device or payload["bindings"] != c.bindings:
        raise StoreError("DEVICE_MISMATCH")


def _register(con, snapshot_id, source, payload, now, *, plan_id=None):
    batch_id = str(uuid4())
    con.execute(
        """INSERT INTO mcp_batches(id,plan_id,snapshot_id,source,state,created,updated,payload)
           VALUES (?,?,?,?,'queued',?,?,?)""",
        (batch_id, plan_id, snapshot_id, source, now, now, _pack(payload)),
    )
    return batch_id


def _register_task(con, batch_id, series, retry_policy, now, *, queued):
    task_id = str(uuid4())
    con.execute(
        """INSERT INTO mcp_tasks(id,batch_id,series_id,state,created,updated,payload)
           VALUES (?,?,?,?,?,?,?)""",
        (task_id, batch_id, series["series_id"], "queued" if queued else "skipped",
         now, now, _pack(series)),
    )
    if queued:
        con.execute(
            """INSERT INTO mcp_operations(id,task_id,kind,state,created,updated,payload)
               VALUES (?,?,'import','queued',?,?,?)""",
            (str(uuid4()), task_id, now, now, _pack(dict(retry_policy=retry_policy))),
        )
    return task_id


def _batch_receipt(batch_id, summary, *, state="queued", revision=1, reused=False):
    return dict(batch_id=batch_id, state=state, revision=revision, reused=reused,
                accepted_count=summary["accepted_count"], skipped_count=summary["skipped_count"])


def _start_batch(c, con, args, now):
    plan_id = args["plan_id"]
    previous = con.execute("SELECT id,state,revision,payload FROM mcp_batches WHERE plan_id=?",
                           (plan_id,)).fetchone()
    if previous is not None:
        payload = json.loads(previous["payload"])
        _check_device(c, payload)
        return _batch_receipt(previous["id"], payload["summary"], state=previous["state"],
                              revision=previous["revision"], reused=True)

    plan = load_snapshot(c.db, plan_id, "plan", now, con=con)
    _check_device(c, plan)
    summary = plan["summary"]
    if not summary["accepted_count"]:
        raise StoreError("UNSUPPORTED_OPTIONS")
    snapshot_id = copy_snapshot(con, plan_id, "plan", now)
    payload = {key: plan[key] for key in ("device", "bindings", "manifest_id", "summary",
                                         "retry_policy", "issues")}
    payload["import_only"] = False
    batch_id = _register(con, snapshot_id, plan["source"]["source"], payload, now, plan_id=plan_id)
    for series in plan["series"]:
        _register_task(con, batch_id, series, plan["retry_policy"], now,
                       queued=series["choice"] is not None)
    return _batch_receipt(batch_id, summary)


def _import_series(c, con, args, now):
    manifest_id = args["manifest_id"]
    manifest = load_snapshot(c.db, manifest_id, "manifest", now, con=con)
    group = next((row for row in manifest["groups"] if row["series_id"] == args["series_id"]), None)
    if group is None:
        raise StoreError("NOT_FOUND")
    snapshot_id = copy_snapshot(con, manifest_id, "manifest", now)
    retry_policy = args["retry_policy"]
    payload = dict(device=c.device, bindings=c.bindings, manifest_id=manifest_id, import_only=True,
                   summary=dict(accepted_count=1, skipped_count=0, issue_count=0, max_files=0),
                   retry_policy=retry_policy, issues=[])
    batch_id = _register(con, snapshot_id, manifest["source"], payload, now)
    series = dict(group, options=None, choice=None, max_files=0, skip_reasons=[], disk_bytes=None)
    task_id = _register_task(con, batch_id, series, retry_policy, now, queued=True)
    return dict(batch_id=batch_id, task_id=task_id)


def _start_series(c, con, args, now):
    task_id = args["task_id"]
    row = con.execute(
        """SELECT task.*, batch.payload AS batch_payload FROM mcp_tasks task
           JOIN mcp_batches batch ON batch.id=task.batch_id WHERE task.id=?""",
        (task_id,),
    ).fetchone()
    if row is None:
        raise StoreError("NOT_FOUND")
    batch = json.loads(row["batch_payload"])
    _check_device(c, batch)
    if not batch["import_only"] or row["state"] != "ready" or row["fingerprint"] is None:
        raise StoreError("REVISION_CONFLICT")
    if row["fingerprint"] != args["fingerprint"]:
        raise StoreError("SOURCE_CHANGED")
    series = prepare_series(c, json.loads(row["payload"]), {}, args["options"])
    if series["choice"] is None:
        raise StoreError("UNSUPPORTED_OPTIONS")

    retry_policy = dict(args["retry_policy"], transfer_retries=batch["retry_policy"]["transfer_retries"])
    batch.update(import_only=False, retry_policy=retry_policy)
    batch["summary"]["max_files"] = series["max_files"]
    batch_id = row["batch_id"]
    con.execute("UPDATE mcp_tasks SET state='queued',revision=revision+1,updated=?,payload=? WHERE id=?",
                (now, _pack(series), task_id))
    con.execute("UPDATE mcp_batches SET state='queued',payload=? WHERE id=?", (_pack(batch), batch_id))
    revision = bump(con, batch_id, now)
    options = series["options"]
    public_options = dict(options, mix={key: value for key, value in options["mix"].items()
                                        if key != "windows"})
    return dict(batch_id=batch_id, revision=revision, options=public_options, retry_policy=retry_policy)


_COMMANDS = {"start_batch": _start_batch, "import_series": _import_series, "start_series": _start_series}


def accept(c: Coordinator, name: str, args: dict, now: float) -> dict:
    """Record the request, durable inputs and its initial receipt atomically."""
    if name not in _COMMANDS:
        raise ValueError("unknown batch command")
    normalized = validate_call(name, args)
    request_id = normalized.pop("request_id")
    if name in {"import_series", "start_series"}:
        normalized["retry_policy"] = RetryPolicy.model_validate(normalized.get("retry_policy", {})).model_dump()
    if name == "start_series":
        normalized.setdefault("options", {})
    digest = stamp(normalized)

    with c.db.tx(write=True) as con:
        request = con.execute("SELECT name,digest,result FROM mcp_requests WHERE request_id=?",
                              (request_id,)).fetchone()
        if request is not None:
            if request["name"] != name or request["digest"] != digest:
                raise StoreError("IDEMPOTENCY_CONFLICT")
            return json.loads(request["result"])
        receipt = _COMMANDS[name](c, con, normalized, now)
        con.execute(
            "INSERT INTO mcp_requests(request_id,name,digest,batch_id,result,created) VALUES (?,?,?,?,?,?)",
            (request_id, name, digest, receipt["batch_id"], _pack(receipt), now),
        )
        return receipt
