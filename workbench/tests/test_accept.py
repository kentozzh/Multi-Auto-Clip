import httpx

from workbench.accept import summarize, watch


def test_single_side_accounting():
    row = {
        "id": "onlyb",
        "status": "全部交付",
        "plan": {"episodes": [{}], "fingerprint": "ok", "bytes": 12},
        "submitted": 5,
        "latest": [
            {
                "side": "b",
                "live": {"ready": 2, "selected": 1},
                "sent": 6,
                "accepted": 7,
                "first": 22,
                "finished": 24,
            }
        ],
    }
    result = summarize(row)
    assert "a" not in result and result["b"]["files"] == 2
    assert result["timing"]["b"]["finished"] == 19


def test_disconnected_poll_only_repeats_get(monkeypatch):
    methods = []

    def handle(req):
        methods.append(req.method)
        if len(methods) == 1:
            raise httpx.RemoteProtocolError("disconnect")
        return httpx.Response(
            200,
            json={"latest": [{"side": "a", "state": "done", "live": {}, "why": None}]},
        )

    monkeypatch.setattr("time.sleep", lambda *_: None)
    with httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(handle)
    ) as c:
        assert watch(c, "test")["latest"][0]["state"] == "done"
    assert methods == ["GET", "GET"]
