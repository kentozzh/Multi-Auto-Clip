import pytest

from workbench.intake import Gate, checksum
from workbench.review import playlist


def test_playlist_order_integrity_and_scope(tmp_path):
    base = tmp_path / "archive"
    base.mkdir()
    f = base / "剧 #01.mp4"
    f.write_bytes(b"ok")
    item = {
        "file": f.name,
        "side": "a",
        "label": "2–3",
        "variant": "enhanced",
        "outcome": "base",
        "sha256": checksum(f),
        "bytes": 2,
        "duration_ms": 7000,
    }
    second = base / "fallback.mp4"
    second.write_bytes(b"ok")
    rows = playlist(base, [item, {**item, "outcome": "fallback", "file": second.name}])
    assert rows[0]["kind"] == "基础回退"
    assert "%23" in rows[1]["url"]
    f.write_bytes(b"no")
    with pytest.raises(Gate):
        playlist(base, [item])
    outside = tmp_path / "oops.mp4"
    outside.write_bytes(b"ok")
    with pytest.raises(Gate):
        playlist(base, [{**item, "file": "../oops.mp4"}])
