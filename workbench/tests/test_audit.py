import pytest

from workbench.audit import check_report, packet_counts
from workbench.intake import Gate


def test_decode_order_and_reordered_frames():
    packets = [
        {"stream_index": 0, "dts": 0, "pts": 0},
        {"stream_index": 1, "dts": 0, "pts": 0},
        {"stream_index": 0, "dts": 7000, "pts": 47000},
        {"stream_index": 0, "dts": 47000, "pts": 7000},
    ]
    assert packet_counts(packets, [0, 1]) == {0: 3, 1: 1}
    for key in ("dts", "pts"):
        with pytest.raises(Gate):
            packet_counts(
                [*packets, {"stream_index": 0, "pts": 48000, "dts": 48000, key: 7000}],
                [0, 1],
            )
    with pytest.raises(Gate):
        packet_counts(packets, [0, 2])


def test_full_report_cannot_drop_or_reassign_a_variant():
    rows = [
        {
            "side": "b",
            "label": "1",
            "variant": v,
            "job": "j",
            "batch": "b",
            "file": v,
            "sha256": v,
            "bytes": 1,
            "path": f"/episodes/j/outputs/1/{v}",
            "status": "ready",
            "attempt": 1,
        }
        for v in ("highlight", "prefixed")
    ]
    r = {
        "choice": {
            "sides": ["b"],
            "target": 1,
            "variants": ["highlight", "prefixed"],
            "max_files": 2,
        },
        "series": {"episodes": [{}], "first": 1},
        "status": "全部交付",
        "missing": [],
        "files": rows,
        "attempts": [
            {
                "state": "done",
                "side": "b",
                "batch": "b",
                "attempt": 1,
                "live": {"items": rows, "ready": 2, "selected": 1},
            }
        ],
        "events": [
            {
                "type": "archived",
                "details": {
                    "job": "j",
                    "source": x["path"],
                    "size": 1,
                    "sha256": x["sha256"],
                    "name": x["file"],
                },
            }
            for x in rows
        ],
    }
    check_report(r)
    for files in (
        rows[:1],
        [rows[0], dict(rows[0], file="another")],
        [rows[0], dict(rows[1], batch="other")],
        [rows[0], dict(rows[1], sha256="wrong")],
    ):
        with pytest.raises(Gate):
            check_report(dict(r, files=files))
