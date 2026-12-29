"""Per-episode, persisted transfer accounting. Keep signed origin URLs in memory only."""

import http.client
import ssl
import time
from collections.abc import Callable, Iterator
from contextlib import closing

import httpx

from .intake import MAX_FILE, Gate, Limited


class TransferError(Gate):
    """A budgeted transfer failed before the receiver could commit a file."""

    def __init__(self, code, *, retryable=False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class Transfer:
    def __init__(self, db, key, source, index):
        self.db = db
        self.key = key
        self.source = source
        self.index = index
        self.policy = Limited()
        self.size = self.active = 0
        self.retry = False
        for r in reversed(db.events(key)):
            if r["type"] not in {"transfer", "transfer_retry"}:
                continue
            d = r["details"]
            if (d["source"], d["index"]) != (source, index):
                continue
            self.policy.__dict__.update(d["policy"])
            self.size, self.active = d["size"], d["active"]
            self.retry = d["disconnected"]
            break
        self.start = None

    def begin(self):
        self.start = time.monotonic()
        self.started_precise = time.perf_counter()
        self.last_precise = self.started_precise
        self.last = self.start
        self.before = self.size
        if self.retry:
            self.policy.retry(
                time.time(), self.size / self.active if self.active else 0
            )
            self._record("transfer_retry", False)
        self.retry = False
        self.policy.tick(time.time())

    def observe(self, size):
        self.size += size
        self.policy.pace(self.last, size)
        self.last = time.monotonic()
        self.last_precise = time.perf_counter()

    def finish(self, disconnected=False):
        self.active += max(self.last_precise - self.started_precise, 0)
        self.retry = disconnected
        self._record("transfer", disconnected)

    def _record(self, kind, disconnected):
        self.db.record(
            self.key,
            kind,
            source=self.source,
            index=self.index,
            policy=vars(self.policy),
            size=self.size,
            bytes=self.size - self.before,
            active=self.active,
            disconnected=disconnected,
            bytes_per_second=round(self.size / self.active) if self.active else None,
        )


class Distribution(httpx.SyncByteStream):
    """Count the actual multipart body. No replay on disconnect or lost response."""

    def __init__(self, stream, transfer):
        self.stream = stream
        self.transfer = transfer
        self.finished = False

    def __iter__(self):
        t = self.transfer
        t.begin()
        for block in self.stream:
            yield block
            t.observe(len(block))
        self.finished = True
        t.last_precise = time.perf_counter()
        t.finish()

    def close(self):
        self.stream.close()


def distribute(client, db, key, side, files, fields, *, endpoint="/batches"):
    request = client.build_request(
        "POST", endpoint, files=files, data=fields, timeout=1800
    )
    transfer = Transfer(db, key, "local_" + side, 0)
    body = Distribution(request.stream, transfer)
    request.stream = body
    try:
        return client.send(request)
    except (httpx.TransportError, OSError):
        if not body.finished:
            if transfer.start is None:
                transfer.begin()
            transfer.finish(True)
        raise


def remote(address: str, index: int, transfer: Transfer, *,
           retry_budget: Callable[[], bool] | None = None) -> Iterator[bytes]:
    """Stream once, sharing any pre-body retries with the caller's durable budget."""
    from auto_clip.media.download import DownloadError, _connect, parse_url

    deadline = time.monotonic() + 900
    try:
        url = parse_url(address, index)
        redirects = attempt = 0
        while redirects <= 5:
            transfer.begin()
            sent = disconnected = False
            try:
                with closing(_connect(url, index)) as conn:
                    conn.request(
                        "GET",
                        url.raw_path.decode("ascii"),
                        headers={"Host": url.netloc.decode("ascii"), "Connection": "close"},
                    )
                    with conn.getresponse() as r:
                        if r.status in (301, 302, 303, 307, 308) and r.getheader("Location"):
                            url = parse_url(str(url.join(r.getheader("Location"))), index)
                            redirects += 1
                            attempt = 0
                            continue
                        if r.status == 200 and not (r.length and r.length > MAX_FILE):
                            while block := r.read1(1024 * 1024):
                                if time.monotonic() > deadline:
                                    raise Gate(f"第 {index} 集超时")
                                sent = True
                                transfer.observe(len(block))
                                yield block
                            if r.length:
                                raise ConnectionResetError()
                            return
                        if r.status not in (502, 503, 504) or (retry_budget is None and attempt == 2):
                            raise Gate(f"第 {index} 集下载失败或过大")
            except ssl.SSLCertVerificationError:
                raise Gate("证书验证失败") from None
            except (ConnectionError, TimeoutError, http.client.IncompleteRead):
                disconnected = True
                if sent and retry_budget is not None:
                    raise TransferError("SERVICE_UNAVAILABLE", retryable=True) from None
                if sent or (retry_budget is None and attempt == 2):
                    raise Gate(f"第 {index} 集连接中断，请补传") from None
            except OSError:
                if retry_budget is None:
                    raise
                disconnected = True
                if sent:
                    raise TransferError("SERVICE_UNAVAILABLE", retryable=True) from None
            finally:
                transfer.finish(disconnected)
            if retry_budget is None:
                attempt += 1
                time.sleep(0.5 * attempt)
            elif not retry_budget():
                raise TransferError("RETRY_EXHAUSTED")
        raise Gate("重定向次数过多")
    except Gate:
        raise
    except (OSError, ValueError, DownloadError, http.client.HTTPException, httpx.InvalidURL):
        raise Gate(f"第 {index} 集下载失败，请核对地址") from None
