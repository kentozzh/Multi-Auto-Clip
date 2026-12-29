import json
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest

from workbench.batch_store import StoreError, save_snapshot
from workbench.intake import Gate, Limited
from workbench.ledger import Ledger
from workbench.transfer import Transfer, remote


class Response:
    def __init__(self, status, blocks=(), location=None, length=None):
        self.status = status
        self.blocks = iter(blocks)
        self.location = location
        self.length = length

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def getheader(self, name):
        assert name == "Location"
        return self.location

    def read1(self, _):
        return next(self.blocks, b"")


def origin(monkeypatch, steps):
    requests = []
    responses = iter(steps)

    class Connection:
        def request(self, method, path, *, headers):
            assert method == "GET" and headers["Host"] == "media.example"
            requests.append(path)

        def getresponse(self):
            step = next(responses)
            if isinstance(step, Exception):
                raise step
            return step

        def close(self):
            pass

    def connect(url, _):
        assert url.host == "media.example"
        return Connection()

    monkeypatch.setattr("auto_clip.media.download._connect", connect)
    return requests


def import_op(db, limit):
    batch, task, op = (str(uuid4()) for _ in range(3))
    snapshot = save_snapshot(db, "manifest", {}, 0)
    with db.tx() as con:
        con.execute("INSERT INTO mcp_batches(id,snapshot_id,source,state,created,updated) "
                    "VALUES (?,?,'xlsx','queued',0,0)", (batch, snapshot))
        con.execute("INSERT INTO mcp_tasks(id,batch_id,series_id,state,created,updated,payload) "
                    "VALUES (?,?,?,'queued',0,0,'{}')", (task, batch, str(uuid4())))
        con.execute("INSERT INTO mcp_operations(id,task_id,kind,state,created,updated,payload) "
                    "VALUES (?,?,'import','queued',0,0,?)",
                    (op, task, json.dumps({"retry_policy": {"transfer_retries": limit}})))
    return op


def test_persist_retry_budget(tmp_path, monkeypatch):
    requests = origin(monkeypatch, [Response(503), Response(200, [b"partial"], length=10)])
    slept = []
    monkeypatch.setattr("workbench.transfer.time.sleep", slept.append)
    db = Ledger(tmp_path)
    key = str(uuid4())
    claims = []

    def permission():
        claims.append(True)
        return False

    with pytest.raises(Gate) as failed:
        list(remote("http://media.example/origin", 1, Transfer(db, key, "public", 1),
                    retry_budget=permission))
    assert failed.value.code == "RETRY_EXHAUSTED"
    assert claims == [True] and requests == ["/origin"] and slept == []

    from workbench.batch_retry import claim_transfer_attempt, transfer_operation
    from workbench.transfer import TransferError

    producer = import_op(db, 3)
    subscriber = import_op(db, 0)
    scope = ("stable source identity", "synthetic series", 1, "download")
    primary = transfer_operation(db, producer, *scope, 0)
    shared = transfer_operation(db, subscriber, *scope, 0)
    assert shared["owner_id"] == primary["id"]
    assert shared["retry_policy"]["transfer_retries"] == 3
    assert transfer_operation(db, producer, *scope, 0) == primary

    requests = origin(monkeypatch, [Response(503), Response(302, location="/stream"),
                                    Response(200, [b"partial"], length=10),
                                    Response(503), ConnectionResetError()])
    key = primary["id"]

    def run(db, op_id):
        def admit():
            try:
                attempt = claim_transfer_attempt(db, op_id, 100)
            except StoreError as error:
                assert error.code == "RETRY_EXHAUSTED"
                return False
            if attempt["delay"]:
                slept.append(attempt["delay"])
            return True

        assert admit()
        return remote("http://media.example/origin", 1, Transfer(db, key, "public", 1),
                      retry_budget=admit)

    with pytest.raises(TransferError) as interrupted:
        list(run(db, key))
    assert interrupted.value.retryable and interrupted.value.code == "SERVICE_UNAVAILABLE"
    db = Ledger(tmp_path)
    with pytest.raises(TransferError) as exhausted:
        list(run(db, shared["id"]))
    assert exhausted.value.code == "RETRY_EXHAUSTED" and not exhausted.value.retryable
    assert requests == ["/origin", "/origin", "/stream", "/origin", "/origin"]
    assert slept == [2, 5, 15]
    with pytest.raises(StoreError, match="RETRY_EXHAUSTED"):
        claim_transfer_attempt(db, key, 100)
    transfer = Transfer(db, key, "public", 1)
    assert transfer.policy.retries == 1 and transfer.retry
    assert Transfer(db, key, "public", 2).policy.retries == 0

    zero = transfer_operation(db, subscriber, *scope[:2], 2, scope[3], 0)
    higher = transfer_operation(db, producer, *scope[:2], 2, scope[3], 0)
    assert higher["owner_id"] == zero["id"] and higher["retry_policy"]["transfer_retries"] == 0
    assert claim_transfer_attempt(db, zero["id"], 0)["delay"] == 0
    with pytest.raises(StoreError, match="RETRY_EXHAUSTED"):
        claim_transfer_attempt(db, higher["id"], 100)

    limited = Limited()
    limited.limit = 10_000_000
    for retry in range(6):
        limited.retry(retry, 12_000_000)
        if retry == 2:
            assert limited.limit == 8_000_000
    assert limited.limit == 6_400_000
    limited.tick(305)
    assert limited.limit == 8_000_000
    limited.tick(605)
    assert limited.limit == 10_000_000 and limited.previous == []
    slow = Limited()
    for retry in range(3):
        slow.retry(retry, 900_000)
    assert slow.limit is None and slow.retries == 3


def test_claim_is_atomic_and_issues_preserve_revision(tmp_path):
    from workbench.batch_retry import claim_retry, record_issue

    db = Ledger(tmp_path)
    op = import_op(db, 3)

    def claim(_):
        try:
            return claim_retry(db, op, "production", 10)
        except StoreError as error:
            assert error.code == "RETRY_EXHAUSTED"
            return None

    with ThreadPoolExecutor(2) as threads:
        got = [entry for entry in threads.map(claim, range(2)) if entry is not None]
    assert got == [dict(op_id=op, used=1, remaining=0, limit=1, delay=2)]
    assert claim_retry(db, op, "reconcile", 10)["used"] == 1
    issue = record_issue(db, op, "SUBMISSION_UNKNOWN", ["reconcile"], 11)
    assert UUID(issue).version == 4
    assert record_issue(db, op, "SUBMISSION_UNKNOWN", ["reconcile"], 12) == issue
    with db.tx(False) as con:
        row = con.execute("SELECT * FROM mcp_issues WHERE id=?", (issue,)).fetchone()
        assert row["revision"] == 1 and row["state"] == "open"
        assert json.loads(row["payload"]) == {"actions": ["reconcile"]}
        assert con.execute("SELECT revision FROM mcp_batches").fetchone()[0] == 4


def test_disconnect_retry_strike_is_recorded_before_io(tmp_path):
    db = Ledger(tmp_path)
    key = str(uuid4())
    interrupted = Transfer(db, key, "public", 1)
    interrupted.begin()
    interrupted.finish(True)

    retry = Transfer(db, key, "public", 1)
    retry.begin()
    assert retry.policy.retries == 1

    restarted = Transfer(Ledger(tmp_path), key, "public", 1)
    assert restarted.policy.retries == 1 and not restarted.retry
    restarted.begin()
    restarted.finish()
    assert restarted.policy.retries == 1
