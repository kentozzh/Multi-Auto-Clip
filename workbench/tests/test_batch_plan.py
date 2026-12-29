from collections import Counter
from fractions import Fraction
from uuid import UUID

import pytest
from openpyxl import Workbook

from workbench.batch_store import StoreError, load_snapshot
from workbench.control import Coordinator
from workbench.ledger import Ledger
from workbench.manifest import scan
from workbench.mcp_contract import result


def source(tmp_path, titles):
    root = tmp_path / "input"
    root.mkdir()
    for title, start, stop in titles:
        folder = root / title
        folder.mkdir()
        for index in range(start, stop + 1):
            (folder / f"ep{index}.mp4").write_bytes(b"synthetic")
    db = Ledger(tmp_path / "ledger")
    controller = Coordinator(db, {}, {}, lambda *_: pytest.fail("preview called admission"))
    return controller, scan(db, root, (root,), 100)


def test_count_and_ranges(tmp_path):
    from workbench.batch_plan import preview, windows

    c, manifest = source(tmp_path, [("long", 1, 15), ("short", 9, 12), ("single", 4, 4)])
    manifest_id = manifest["manifest_id"]
    ids = {group["title"]: group["series_id"] for group in manifest["summary"]["groups"]}
    c.device = "cpu"
    args = dict(manifest_id=manifest_id, series_ids=[ids["long"]], defaults={
        "highlights": {"target": {"mode": "half"}}, "schedule": "relay",
    })
    data = preview(c, args, 101)
    assert result(data, [], None, name="preview_batch")["ok"]
    assert UUID(data["plan_id"]).version == 4
    options = data["items"][0]["options"]
    assert options["mix"]["max_files"] == 39
    assert options["highlights"]["per_variant"] == {"highlight": 8, "prefixed": 8}
    assert options["schedule"] == "sequential"
    assert options["schedule_reason"] == "CPU_SEQUENTIAL_ONLY"
    assert data["disk_bytes"] > 15 * len(b"synthetic")
    assert "MEDIA_DURATIONS" in data["unknowns"]

    c.device = "gpu"
    c.enable_staggered(relay=True)
    assert preview(c, args, 101)["items"][0]["options"]["schedule"] == "relay"
    args["overrides"] = [{"series_id": ids["long"], "options": {
        "mix": {"mode": "produce_n", "count": 10, "range": {"first": 2, "last": 14}},
        "highlights": {"range": {"first": 7, "last": 8}},
    }}]
    limited = preview(c, args, 102)
    again = preview(c, args, 102)
    assert limited["plan_id"] != again["plan_id"]
    plan = load_snapshot(c.db, limited["plan_id"], "plan", 102)
    again_plan = load_snapshot(c.db, again["plan_id"], "plan", 102)
    mix = plan["series"][0]["options"]["mix"]
    assert mix == again_plan["series"][0]["options"]["mix"]
    assert mix["max_files"] == 10 and len({tuple(pair) for pair in mix["windows"]}) == 10
    assert mix["range"] == {"first": 2, "last": 14}
    highlights = limited["items"][0]["options"]["highlights"]
    assert highlights["range"] == {"first": 7, "last": 8}
    assert highlights["per_variant"] == {"highlight": 2, "prefixed": 2}
    limited_options = limited["items"][0]["options"]
    assert limited_options["schedule"] == "sequential"
    assert limited_options["schedule_reason"] == "SEQUENTIAL_BRANCHES"
    assert limited_options["option_sources"] == {"mix": "override", "highlights": "override", "schedule": "defaults"}
    assert windows(9, 12, 1) == [(9, 12)]

    args.pop("overrides")
    args["defaults"]["mix"] = {"mode": "select_n", "count": 10}
    selected = preview(c, args, 103)["items"][0]["options"]["mix"]
    assert selected["max_files"] == 39 and selected["selection_target"] == 10

    single_args = dict(manifest_id=manifest_id, series_ids=[ids["single"]])
    single = preview(c, single_args, 104)["items"][0]
    assert single["skip_reasons"] == [{"branch": "mix", "code": "MIX_REQUIRES_TWO_EPISODES"}]
    assert single["max_files"] == 2
    single_args["defaults"] = {"highlights": {"variants": []}}
    assert preview(c, single_args, 104)["accepted_count"] == 0

    args["overrides"] = [{"series_id": ids["long"], "options": {}}] * 2
    with pytest.raises(ValueError):
        preview(c, args, 105)
    with pytest.raises(StoreError, match="UNSUPPORTED_OPTIONS"):
        preview(c, dict(args, overrides=[{"series_id": str(UUID(int=1)), "options": {}}]), 105)
    with pytest.raises(StoreError, match="UNSUPPORTED_OPTIONS"):
        preview(c, dict(args, overrides=[], defaults={"mix": {"range": {"first": 0, "last": 2}}}), 105)
    with pytest.raises(StoreError, match="UNSUPPORTED_OPTIONS"):
        preview(c, dict(args, defaults={"mix": {"mode": "off"}}, overrides=[{
            "series_id": ids["long"], "options": {"highlights": {"variants": []}},
        }]), 105)
    with c.db.tx(write=False) as db:
        for table in ("series", "attempts", "mcp_batches", "mcp_tasks", "mcp_requests"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_plan_pagination_uses_frozen_source(tmp_path):
    from workbench.batch_plan import preview
    from workbench.batch_store import SNAPSHOT_TTL

    c, manifest = source(tmp_path, [("a", 9, 12), ("b", 3, 4)])
    args = dict(manifest_id=manifest["manifest_id"], limit=1)
    first = preview(c, args, 110)
    assert first["items"][0]["title"] == "a"
    continued = dict(args, cursor=first["next_cursor"])
    c.enable_staggered(relay=True)
    second = preview(c, continued, 100 + SNAPSHOT_TTL)
    assert second["plan_id"] == first["plan_id"]
    assert second["expires_at"] == first["expires_at"]
    assert second["items"][0]["title"] == "b"
    assert second["items"][0]["options"]["schedule"] == "sequential"
    assert second["next_cursor"] is None
    with pytest.raises(StoreError, match="CURSOR_EXPIRED"):
        preview(c, dict(continued, defaults={"schedule": "sequential"}), 111)
    with pytest.raises(StoreError, match="CURSOR_EXPIRED"):
        preview(c, continued, 110 + SNAPSHOT_TTL)
    payload = load_snapshot(c.db, first["plan_id"], "plan", 110)
    assert len(payload["series"]) == 2 and len(payload["source"]["files"]) == 6
    assert payload["source"]["root"] and "root" not in first
    assert "episodes" not in first["items"][0]


def test_rejects_override_for_unselected_group(tmp_path):
    from workbench.batch_plan import preview

    c, manifest = source(tmp_path, [("a", 9, 12), ("b", 3, 4)])
    a, b = manifest["summary"]["groups"]
    args = dict(manifest_id=manifest["manifest_id"], series_ids=[a["series_id"]], overrides=[
        {"series_id": b["series_id"], "options": {"mix": {"range": {"first": 2, "last": 4}}}},
    ])
    with pytest.raises(StoreError, match="UNSUPPORTED_OPTIONS"):
        preview(c, args, 101)
    with c.db.tx(write=False) as db:
        assert db.execute("SELECT count(*) FROM mcp_snapshots WHERE kind='plan'").fetchone()[0] == 0


def test_xlsx_unknown_size_and_source_issues(tmp_path):
    from workbench.batch_plan import preview
    from workbench.sheet_source import parse_sheet

    path = tmp_path / "input.xlsx"
    book = Workbook()
    book.active.append(("短剧名", "短剧集号", "video_url"))
    address = "https://example.invalid/episode.mp4?sig=preview-test"
    book.active.append(("example", 9, address))
    book.active.append(("error", 1, "invalid"))
    book.active.append(("example", 10, address + "2"))
    book.save(path)
    c = Coordinator(Ledger(tmp_path / "ledger"), {}, {}, None)
    c.enable_staggered(relay=True)
    parsed = parse_sheet(c.db, path, (tmp_path,), 100)
    args = dict(manifest_id=parsed["manifest_id"], defaults={"mix": {"mode": "produce_n", "count": 3}},
                retry_policy={"production_retries": 0})
    previewed = preview(c, args, 101)
    item, issue = previewed["items"]
    assert item["disk_bytes"] is None and previewed["disk_bytes"] is None
    assert previewed["unknowns"] == ["MEDIA_DURATIONS", "SOURCE_BYTES"]
    assert issue == {"kind": "source_issue", "code": "INVALID_SOURCE", "row": 3}
    assert item["options"]["mix"]["shortfall"] == 2
    assert item["options"]["mix"]["strict_subset"] is False
    assert item["options"]["schedule"] == "sequential"
    frozen = load_snapshot(c.db, previewed["plan_id"], "plan", 101)
    assert frozen["retry_policy"]["production_retries"] == 0
    assert frozen["source"]["workbook"]["path"] == str(path)
    assert all("address_sha256" in row for row in frozen["source"]["files"])
    assert "preview-test" not in str(frozen) + str(previewed)


def test_window_ties_and_safe_integer_indices():
    from workbench.batch_plan import windows

    last = 2**53 - 1
    first = last - 14
    candidates = {pair: set(range(pair[0], pair[1] + 1)) for pair in windows(first, last, None)}
    coverage = set()
    chosen = []
    widths = Counter()

    def rank(pair):
        indices = candidates[pair]
        overlap = max((Fraction(len(indices & previous), len(indices | previous)) for previous in chosen),
                      default=0)
        return (-len(indices - coverage), widths[len(indices)], overlap, pair[0], len(indices))

    for actual in windows(first, last, 38):
        assert actual == min(candidates, key=rank)
        indices = candidates.pop(actual)
        chosen.append(indices)
        widths[len(indices)] += 1
        coverage.update(indices)
    assert len(candidates) == 1
    assert len(set(windows(last - 199, last, 593))) == 593
    assert len(windows(last - 199, last, 594)) == 594
