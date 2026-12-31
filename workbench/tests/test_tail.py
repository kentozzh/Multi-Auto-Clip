import hashlib
from fractions import Fraction

import av
import numpy as np
import pytest

from workbench import intake
from workbench.ledger import Ledger
from workbench.library import Library


def sample(path, kind="same"):
    with av.open(str(path), "w", format="mp4") as c:
        stream = c.add_stream("libx264", rate=25)
        stream.width = stream.height = 64
        stream.pix_fmt = "yuv420p"
        stream.options = {"crf": "16", "bf": "2"}
        for n in range(12):
            level = 90 if n >= 9 and kind == "same" else 10 + n * 8
            image = np.full((64, 64, 3), level, np.uint8)
            frame = av.VideoFrame.from_ndarray(image, format="rgb24")
            frame.pts = n
            for packet in stream.encode(frame):
                c.mux(packet)
        for packet in stream.encode():
            if kind != "normal" and packet.pts == (6 if kind == "middle" else 11):
                packet.pts -= 1
            c.mux(packet)
    return path.read_bytes()


def test_repair_before_sealing_and_reuse_preserves_original_identity(tmp_path):
    from tools.maac import stage_ui
    from workbench.tests.test_batch_import import drain, one
    from workbench.manifest import scan
    from workbench.control import Coordinator

    src = tmp_path / "input" / "show"
    src.mkdir(parents=True)
    raw = sample(src / "1.mp4")
    db = Ledger(tmp_path / "ledger")
    c = Coordinator(db, {}, {}, None)
    c.library = Library(db, edition="test")
    manifest = scan(db, src.parent, (tmp_path,), 100)
    task = one(c, manifest)
    assert drain(c, task, (tmp_path,))["state"] == "ready"
    key, = db.keys()
    path = db.sources / key / "1.media"
    with av.open(str(path)) as media:
        assert [frame.pts for frame in media.decode(video=0)] == list(range(0, 5632, 512))
    plan = db.view(key)["plan"]
    ep, = plan["episodes"]
    assert ep["sha256"] == intake.checksum(path)
    assert ep["size"] == path.stat().st_size
    assert ep["original_sha256"] == hashlib.sha256(raw).hexdigest() != ep["sha256"]
    assert (src / "1.mp4").read_bytes() == raw
    assert plan["warnings"] and "尾帧" in plan["warnings"][0]
    copy = c.library.reuse(key, 1, 1, "copy")
    assert db.view(copy)["plan"]["episodes"][0]["original_sha256"] == ep["original_sha256"]
    assert (tmp_path / stage_ui(tmp_path) / "tail.py").is_file()


@pytest.mark.parametrize("kind", ["normal", "other", "middle"])
def test_healthy_different_or_interior_frames_are_never_changed(tmp_path, kind):
    raw = sample(tmp_path / "source.mp4", kind)
    info = intake.receive(tmp_path, 1, [raw], len(raw))
    assert (tmp_path / "1.media").read_bytes() == raw
    assert "original_sha256" not in info
    assert not list(tmp_path.glob("*.part"))


def test_only_short_aac_header_rounding_with_identical_packets_is_accepted():
    from workbench import tail

    # v28 EP01: 5509 complete AAC packets, but a shorter edit-list duration.
    clock = Fraction(1, 48000)
    assert tail.audio_duration_ok(5641152, 5641216, 5641216, clock)
    assert not tail.audio_duration_ok(5641152, 5641216, 5642240, clock)
    assert not tail.audio_duration_ok(5641152, 5642176, 5642176, clock)
    assert not tail.audio_duration_ok(5641152, 5641100, 5641100, clock)


def test_failed_replacement_keeps_original_and_no_temp_files(tmp_path, monkeypatch):
    from workbench import tail

    raw = sample(tmp_path / "source.mp4")
    attempts = []

    def busy(candidate, upload):
        attempts.append(upload)
        raise PermissionError("locked")

    monkeypatch.setattr(tail.os, "replace", busy)
    info = intake.receive(tmp_path, 1, [raw])
    assert len(attempts) == 1 and not list(tmp_path.glob("*.part"))
    assert info["sha256"] == hashlib.sha256(raw).hexdigest()
    assert (tmp_path / "1.media").read_bytes() == raw
