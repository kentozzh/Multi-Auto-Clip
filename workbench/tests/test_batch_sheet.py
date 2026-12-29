import os
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook

from workbench.batch_store import StoreError, load_snapshot
from workbench.ledger import Ledger
from workbench.manifest import read_manifest


HEADERS = ("短剧名", "短剧集号", "video_url")
SIGNATURE = "synthetic-private-signature"
ADDRESS = f"https://example.invalid/episode.mp4?sig={SIGNATURE}"


def test_sheet_restart_redacted(tmp_path, caplog):
    from workbench.sheet_source import parse_sheet, resolve_link

    path = tmp_path / "sources.xlsx"
    book = Workbook()
    for row in [HEADERS, ("Drama", 10, ADDRESS + "10"), ("Special", "0", ADDRESS),
                ("Drama", 9, ADDRESS + "9"), ("Gap", 1, ADDRESS),
                ("Gap", 3, ADDRESS + "3"), ("Repeat URL", 1, ADDRESS),
                ("Repeat URL", 2, ADDRESS), ("Repeat index", 1, ADDRESS),
                ("Repeat index", 1, ADDRESS + "10"),
                ("Formula", 1, f'="{ADDRESS}"')]:
        book.active.append(row)
    for column, value in enumerate(("Last", 5, ADDRESS), 1):
        book.active.cell(10001, column, value)
    book.create_sheet("Ignored").append((ADDRESS,))
    book.save(path)

    location = tmp_path / "ledger"
    roots = (tmp_path,)
    result = parse_sheet(Ledger(location), path, roots, 0)
    ref = result["manifest_id"]
    assert result["group_count"] == 3
    assert {error["row"] for error in result["row_errors"]} == {6, 8, 10, 11}
    db = Ledger(location)
    payload = load_snapshot(db, ref, "manifest", 1)
    drama = next(group for group in payload["groups"] if group["title"] == "Drama")
    assert [episode["index"] for episode in drama["episodes"]] == [9, 10]
    episode = drama["episodes"][0]
    member = next(row for row in payload["files"] if row["file_ref"] == episode["file_ref"])
    assert member["row"] == 4
    source = {**payload["workbook"], **member}
    assert resolve_link(source, 9, roots) == ADDRESS + "9"
    with pytest.raises(StoreError, match="SOURCE_CHANGED"):
        resolve_link({**source, "address_sha256": "0" * 64}, 9, roots)
    files = read_manifest(db, {"manifest_id": ref, "view": "files"}, 1)["items"]
    assert {row["row"] for row in files} == {2, 3, 4, 10001}
    assert all("address_sha256" not in row for row in files)

    original = path.read_bytes()
    timestamps = path.stat()
    path.write_bytes(original[:-1] + bytes((original[-1] ^ 1,)))
    os.utime(path, ns=(timestamps.st_atime_ns, timestamps.st_mtime_ns))
    with pytest.raises(StoreError, match="SOURCE_CHANGED") as changed:
        resolve_link(source, 9, roots)

    book.active["C1"] = ADDRESS
    book.save(path)
    with pytest.raises(StoreError, match="INVALID_SOURCE") as invalid:
        parse_sheet(db, path, roots, 2)
    for value in (result, payload, files, changed.value, invalid.value, caplog.text):
        assert SIGNATURE not in str(value)
    for stored in location.rglob("*"):
        if stored.is_file():
            assert SIGNATURE.encode() not in stored.read_bytes()


def test_missing_address_cell_only_rejects_its_drama(tmp_path):
    from workbench.sheet_source import parse_sheet

    path = tmp_path / "sources.xlsx"
    book = Workbook()
    book.active.append(HEADERS)
    book.active.append(("Incomplete", 1))
    book.active.append(("Complete", 1, ADDRESS))
    book.active.append(("Incomplete", 2, ADDRESS + "2"))
    book.save(path)

    result = parse_sheet(Ledger(tmp_path / "ledger"), path, (tmp_path,), 0)
    assert [group["title"] for group in result["summary"]["groups"]] == ["Complete"]
    assert result["row_errors"] == [{"code": "INVALID_SOURCE", "row": 2}]


@pytest.mark.parametrize(("limit", "excess"), [
    ("compressed", 0), ("compressed", 1), ("expanded", 0), ("expanded", 1), ("rows", 1),
])
def test_sheet_limits(tmp_path, limit, excess):
    from workbench.intake import MAX_SHEET
    from workbench.sheet_source import parse_sheet

    path = tmp_path / "sources.xlsx"
    book = Workbook()
    book.active.append(HEADERS)
    book.active.append(("Drama", 1, ADDRESS))
    if limit == "rows":
        for column, value in enumerate(("Other", 1, ADDRESS), 1):
            book.active.cell(10002, column, value)
    book.save(path)
    if limit == "compressed":
        original = path.read_bytes()
        with ZipFile(path, "a") as archive:
            archive.writestr("padding", b"")
        size = path.stat().st_size
        path.write_bytes(original)
        with ZipFile(path, "a") as archive:
            archive.writestr("padding", bytes(MAX_SHEET - size + excess))
        assert path.stat().st_size == MAX_SHEET + excess
    elif limit == "expanded":
        with ZipFile(path, "a", compression=ZIP_DEFLATED) as archive:
            expanded = sum(entry.file_size for entry in archive.infolist())
            archive.writestr("padding", bytes(32 * 1024**2 - expanded + excess))
        assert path.stat().st_size < MAX_SHEET

    db = Ledger(tmp_path / "ledger")
    if excess:
        with pytest.raises(StoreError, match="INVALID_SOURCE"):
            parse_sheet(db, path, (tmp_path,), 0)
    else:
        assert parse_sheet(db, path, (tmp_path,), 0)["group_count"] == 1
