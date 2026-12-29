"""Exercise the real HTTP reader with a local fixture; production address policy remains intact."""

import http.client
import io
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import xlsxwriter
from fastapi.testclient import TestClient

from workbench.intake import Gate
from workbench.transfer import Transfer, remote
from workbench.web import create

from .test_control import fixture, ok


@pytest.fixture
def transport(monkeypatch):
    counts = Counter()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            counts[path] += 1
            if path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/direct.mp4?test-signature")
                self.end_headers()
                return
            body = b"0000ftyp" + self.path.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(
                body[:9] if path == "/drop" and counts[path] == 1 else body
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as origin:
        server = threading.Thread(target=origin.serve_forever, daemon=True)
        server.start()

        def connect(url, index):
            assert url.host == "media.example"
            return http.client.HTTPConnection(*origin.server_address, timeout=3)

        monkeypatch.setattr("auto_clip.media.download._connect", connect)
        monkeypatch.setattr("workbench.intake.probe", lambda *_: 45)
        try:
            yield counts
        finally:
            origin.shutdown()
            server.join(3)


def test_many_series_disconnect_duplicate_and_resume(tmp_path, transport):
    c, _ = fixture(tmp_path, ok)
    root = "http://media.example"
    out = io.BytesIO()
    with xlsxwriter.Workbook(out, {"in_memory": True}) as book:
        tab = book.add_worksheet()
        for n, row in enumerate(
            [
                ["短剧名", "短剧集号", "video_url"],
                ["甲", 1, root + "/redirect?test-signature"],
                ["甲", 2, root + "/drop"],
                ["乙", 0, root + "/other.mp4"],
            ]
        ):
            tab.write_row(n, 0, row)

    def open_ui():
        return TestClient(
            create(c, tmp_path / "out", 8100),
            base_url="http://127.0.0.1:8100",
            headers={"x-workbench": "1"},
        )

    with open_ui() as client:
        a, b = [
            x["id"]
            for x in client.post("/api/sheet", content=out.getvalue()).json()["tasks"]
        ]
        assert client.put(f"/api/{a}/episode/1").is_success
        assert client.put(f"/api/{a}/episode/2").status_code == 422
        assert client.post(f"/api/{a}/seal").status_code == 422
        assert client.put(f"/api/{b}/episode/0").is_success
        assert client.post(f"/api/{b}/seal").is_success
        assert client.put(f"/api/{a}/episode/1").status_code == 422
    with open_ui() as client:
        assert (
            client.put(
                f"/api/{a}/episode/2", content=root + "/redirect?test-signature"
            ).status_code
            == 422
        )
        assert client.put(f"/api/{a}/episode/2", content=root + "/drop").is_success
        assert client.post(f"/api/{a}/seal").is_success
        report = client.get(f"/api/task/{a}/report").json()
        assert "test-signature" not in str(report)
        transfers = [e["details"] for e in report["events"] if e["type"] == "transfer"]
        assert transfers[-1]["policy"]["retries"] == 1
        assert report["task"]["received"] == [1, 2]
        assert client.post(
            "/api/new",
            json={"links": root + "/direct.mp4?test-signature", "title": "丙"},
        ).is_success
    assert transport == {"/redirect": 1, "/direct.mp4": 1, "/drop": 2, "/other.mp4": 1}


def test_no_retry_on_private_destination(tmp_path):
    c, key = fixture(tmp_path, ok)
    with pytest.raises(Gate):
        list(remote("http://127.0.0.1/private", 1, Transfer(c.db, key, "public", 1)))


def test_interrupted_transfers_are_independent(tmp_path, monkeypatch):
    c, key = fixture(tmp_path, ok)
    monkeypatch.setattr("time.sleep", lambda _: None)
    stamp = [0.0]
    monkeypatch.setattr("workbench.transfer.time.monotonic", lambda: stamp[0])
    monkeypatch.setattr("workbench.transfer.time.perf_counter", lambda: stamp[0])
    for i in range(7):
        t = Transfer(c.db, key, "upload", 1)
        t.begin()
        stamp[0] += 1
        t.observe(10_000_000)
        t.finish(True)
    assert t.policy.limit == 6_400_000 and t.policy.retries == 6
    assert Transfer(c.db, key, "upload", 2).policy.limit is None
    assert Transfer(c.db, key, "public", 1).policy.limit is None
    assert t.active == 7


def test_short_local_transfer_keeps_measurable_rate(tmp_path, monkeypatch):
    c, key = fixture(tmp_path, ok)
    monkeypatch.setattr("workbench.transfer.time.monotonic", lambda: 0.0)
    t = Transfer(c.db, key, "upload", 1)
    t.begin()
    t.observe(2048)
    t.finish()
    event = c.db.events(key)[-1]["details"]
    assert event["active"] > 0 and event["bytes_per_second"] > 0
