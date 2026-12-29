"""Recover worksheet links from a verified local workbook without storing them."""

from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .batch_store import StoreError, save_snapshot
from .intake import MAX_SHEET, Gate, read_sheet_details
from .ledger import Ledger
from .manifest import check_file, manifest_summary, open_file


def _read(path, roots, identity, error_code):
    try:
        with open_file(path, roots, identity) as stream:
            data = stream.read(MAX_SHEET + 1)
    except OSError:
        raise StoreError(error_code) from None
    if not 0 < len(data) <= MAX_SHEET:
        raise StoreError(error_code)
    return data


def _address_digest(link):
    return sha256(link.encode()).hexdigest()


def parse_sheet(db: Ledger, path: Path, roots: tuple[Path, ...], now: float) -> dict:
    path = Path(path)
    if path.suffix.lower() != ".xlsx":
        raise StoreError("INVALID_SOURCE")
    identity = check_file(path, roots, None)
    data = _read(path, roots, identity, "INVALID_SOURCE")
    try:
        ready, errors = read_sheet_details(data)
    except Gate:
        raise StoreError("INVALID_SOURCE") from None

    error_rows = sorted(row for _, row in errors.values())
    issues = [dict(code="INVALID_SOURCE", row=row) for row in error_rows]
    workbook = dict(path=str(path), identity=identity, sha256=sha256(data).hexdigest(), sheet_index=0)
    payload = dict(source="xlsx", created_at=now, workbook=workbook,
                   groups=[], files=[], issues=issues, ignored_count=0)
    for plan, links, rows in ready:
        series_id = str(uuid4())
        episodes = []
        for episode, link, row in zip(plan["episodes"], links, rows, strict=True):
            index = episode["episode_index"]
            file_ref = str(uuid4())
            episodes.append(dict(index=index, file_ref=file_ref))
            payload["files"].append(dict(file_ref=file_ref, series_id=series_id, status="grouped",
                                         row=row, index=index, address_sha256=_address_digest(link)))
        payload["groups"].append(dict(series_id=series_id, title=plan["title"], episodes=episodes))
    payload["files"].sort(key=lambda member: member["row"])
    ref = save_snapshot(db, "manifest", payload, now)
    return dict(manifest_summary(ref, payload), row_errors=issues)


def resolve_link(source: dict, index: int, roots: tuple[Path, ...]) -> str:
    """Resolve one episode from its manifest workbook metadata and file record."""
    if source["index"] != index or source["sheet_index"] != 0:
        raise StoreError("SOURCE_CHANGED")
    data = _read(Path(source["path"]), roots, source["identity"], "SOURCE_CHANGED")
    if sha256(data).hexdigest() != source["sha256"]:
        raise StoreError("SOURCE_CHANGED")
    try:
        ready, _ = read_sheet_details(data)
    except Gate:
        raise StoreError("SOURCE_CHANGED") from None
    for plan, links, rows in ready:
        offset = index - plan["first"]
        if 0 <= offset < len(rows) and rows[offset] == source["row"]:
            link = links[offset]
            if _address_digest(link) == source["address_sha256"]:
                return link
            break
    raise StoreError("SOURCE_CHANGED")
