"""Read-only, device-local manifests for directory and sheet sources."""

import os
import re
import stat
from collections import Counter
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .batch_store import SNAPSHOT_TTL, StoreError, load_snapshot, page, save_snapshot
from .intake import Gate, MAX_FILE, MAX_TOTAL, draft

_VIDEO = {".mp4", ".mov"}
_REPARSE = stat.FILE_ATTRIBUTE_REPARSE_POINT


def _id():
    return str(uuid4())


def iso_time(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _absolute(path):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise StoreError("ACCESS_DENIED")
    if os.name == "nt" and (
        not re.fullmatch(r"[A-Za-z]:", path.drive)
        or any(
            part.endswith((" ", ".")) or ":" in part or Path(part).is_reserved()
            for part in path.parts[1:]
        )
    ):
        raise StoreError("ACCESS_DENIED")
    return path


def _within(path, roots):
    path = _absolute(path)
    matches = [root for root in map(_absolute, roots) if path.is_relative_to(root)]
    if not matches:
        raise StoreError("ACCESS_DENIED")
    return path, matches


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _FileInfo(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("created", wintypes.FILETIME),
            ("accessed", wintypes.FILETIME),
            ("modified", wintypes.FILETIME),
            ("volume", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    class _FileId(ctypes.Structure):
        _fields_ = [("volume", ctypes.c_uint64), ("id", ctypes.c_ubyte * 16)]

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.HANDLE]
    _kernel.CreateFileW.restype = wintypes.HANDLE
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel.DuplicateHandle.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
    ]
    _kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(_FileInfo)]
    _kernel.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD
    ]

    def _pin_windows(stack, path, directory):
        read_attributes = 0x80
        list_directory = 1
        generic_read = 0x80000000
        share_read = 1
        # Metadata-only access does not participate in share-mode enforcement.
        access = list_directory | read_attributes if directory else generic_read
        open_existing = 3
        open_reparse_point = 0x00200000
        backup_semantics = 0x02000000
        handle = _kernel.CreateFileW(
            str(path), access, share_read, None,
            open_existing, open_reparse_point | backup_semantics, None,
        )
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        stack.callback(_kernel.CloseHandle, handle)
        info = _FileInfo()
        if not _kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.attributes & _REPARSE:
            raise StoreError("ACCESS_DENIED")
        if bool(info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory:
            raise StoreError("INVALID_SOURCE")
        return handle, info

    def _duplicate_windows_fd(handle):
        process = _kernel.GetCurrentProcess()
        duplicate = wintypes.HANDLE()
        same_access = 2
        if not _kernel.DuplicateHandle(process, handle, process, ctypes.byref(duplicate),
                                       0, False, same_access):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(duplicate.value, os.O_RDONLY | os.O_BINARY)
        except OSError:
            _kernel.CloseHandle(duplicate)
            raise

    def _windows_identity(handle, info):
        file_id = _FileId()
        if _kernel.GetFileInformationByHandleEx(handle, 18, ctypes.byref(file_id), ctypes.sizeof(file_id)):
            device = file_id.volume
            inode = int.from_bytes(bytes(file_id.id), "little")
        else:
            device = info.volume
            inode = (info.index_high << 32) | info.index_low
        if not inode:
            raise StoreError("INVALID_SOURCE")
        # Windows FILETIME counts 100 ns since 1601-01-01 UTC.
        modified = (info.modified.dwHighDateTime << 32) | info.modified.dwLowDateTime
        return dict(device=device, inode=inode, size=(info.size_high << 32) | info.size_low,
                    mtime_ns=(modified - 116444736000000000) * 100)


def _pin_posix(stack, path, directory, parent):
    flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else os.O_NONBLOCK)
    descriptor = os.open(path, flags, dir_fd=parent)
    stack.callback(os.close, descriptor)
    info = os.fstat(descriptor)
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise StoreError("INVALID_SOURCE")
    return descriptor, dict(device=info.st_dev, inode=info.st_ino, size=info.st_size,
                            mtime_ns=info.st_mtime_ns)


@contextmanager
def _pin(path, roots, *, directory=False, identity=None):
    with ExitStack() as stack:
        try:
            path, matched_roots = _within(path, roots)
            prefixes = [*reversed(path.parents), path]
            if os.name == "nt":
                pinned = []
                for prefix in prefixes:
                    handle, info = _pin_windows(stack, prefix, directory or prefix != path)
                    pinned.append((handle, info))
                # Windows path comparison is normally case-insensitive, but a directory
                # can enable case-sensitive names. Verify any differently spelled root
                # against the actual pinned object before proceeding.
                for root in matched_roots:
                    offset = len(root.parts) - 1
                    if str(root) == str(prefixes[offset]):
                        break
                    with ExitStack() as alternate:
                        for part in [*reversed(root.parents), root]:
                            candidate, candidate_info = _pin_windows(alternate, part, True)
                        if _windows_identity(candidate, candidate_info) == _windows_identity(*pinned[offset]):
                            break
                else:
                    raise StoreError("ACCESS_DENIED")
                current = None if directory else _windows_identity(handle, info)
                descriptor = handle
            else:
                descriptor = None
                for prefix in prefixes:
                    descriptor, current = _pin_posix(
                        stack, prefix if descriptor is None else prefix.name,
                        directory or prefix != path, descriptor,
                    )
            if identity is not None and identity != current:
                raise StoreError("SOURCE_CHANGED")
        except (OSError, StoreError) as error:
            code = "SOURCE_CHANGED" if identity is not None else (
                error.code if isinstance(error, StoreError) else "INVALID_SOURCE"
            )
            raise StoreError(code) from None
        yield path, descriptor, current


def check_file(path: Path, roots: tuple[Path, ...], identity: dict | None) -> dict:
    """Check confinement and the exact identity of a regular source file."""
    with _pin(path, roots, identity=identity) as (_, _, current):
        return current


@contextmanager
def open_file(path: Path, roots: tuple[Path, ...], identity: dict | None):
    """Read the file while its path is pinned, and recheck it before accepting bytes."""
    with _pin(path, roots, identity=identity) as (checked, descriptor, current):
        with ExitStack() as stream_scope:
            try:
                fd = _duplicate_windows_fd(descriptor) if os.name == "nt" else os.dup(descriptor)
                stream_scope.callback(os.close, fd)
                stream = os.fdopen(fd, "rb", closefd=False)
            except OSError:
                raise StoreError("SOURCE_CHANGED") from None
            with stream:
                yield stream
                check_file(checked, roots, current)


def _entries(path, roots):
    with _pin(path, roots, directory=True) as (checked, descriptor, _):
        with os.scandir(checked if os.name == "nt" else descriptor) as stream:
            entries = []
            for entry in stream:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    info = None
                entries.append((entry.name, info))
            return sorted(entries, key=lambda entry: (entry[0].casefold(), entry[0]))


def _blocked(info):
    return info is None or stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE


def _issue(code, *, row=None, relative_path=None):
    issue = {"code": code}
    if row is not None:
        issue.update(file_ref=row["file_ref"], relative_path=row["relative_path"])
    if relative_path is not None:
        issue["relative_path"] = relative_path
    return issue


def _record(path, root, roots, payload):
    relative = path.relative_to(root).as_posix()
    try:
        identity = check_file(path, roots, None)
    except StoreError as error:
        payload["issues"].append(_issue(error.code, relative_path=relative))
        return None
    row = dict(file_ref=_id(), relative_path=relative, identity=identity, size=identity["size"],
               mtime=iso_time(identity["mtime_ns"] / 1e9), status="unresolved")
    payload["files"].append(row)
    return row


def _scan_subtree(directory, root, roots, payload):
    pending = [directory]
    videos = []
    problem = None
    while pending:
        parent = pending.pop()
        try:
            entries = _entries(parent, roots)
        except (StoreError, OSError):
            payload["issues"].append(_issue("ACCESS_DENIED", relative_path=parent.relative_to(root).as_posix()))
            problem = "ACCESS_DENIED"
            continue
        for name, info in entries:
            path = parent / name
            if _blocked(info):
                payload["issues"].append(_issue("ACCESS_DENIED", relative_path=path.relative_to(root).as_posix()))
                problem = "ACCESS_DENIED"
            elif stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode) and path.suffix.lower() in _VIDEO:
                row = _record(path, root, roots, payload)
                if row is not None:
                    videos.append(row)
                    if parent != directory:
                        problem = problem or "NESTED_VIDEO"
                else:
                    problem = "ACCESS_DENIED"
            else:
                payload["ignored_count"] += 1
    return videos, problem


def _group(title, ordered, payload):
    indices = [index for index, _ in ordered]
    if not indices or type(indices[0]) is not int or indices != list(range(indices[0], indices[0] + len(indices))):
        raise StoreError("EPISODE_SEQUENCE")
    rows = [row for _, row in ordered]
    if any(row["size"] > MAX_FILE for row in rows) or sum(row["size"] for row in rows) > MAX_TOTAL:
        raise StoreError("SOURCE_TOO_LARGE")
    names = [Path(row["relative_path"]).name for row in rows]
    try:
        details = draft(title, indices[0], names, manual=True)
    except Gate:
        raise StoreError("INVALID_GROUP") from None
    group = dict(series_id=_id(), title=details["title"],
                 episodes=[dict(index=index, file_ref=row["file_ref"]) for index, row in ordered])
    payload["groups"].append(group)
    for row in rows:
        row.update(status="grouped", series_id=group["series_id"])


def _auto_group(title, rows, payload):
    ordered = []
    for row in rows:
        numbers = re.findall(r"\d+", Path(row["relative_path"]).stem)
        if not numbers or len(numbers[-1]) > 16:
            raise StoreError("EPISODE_NUMBER_UNKNOWN")
        ordered.append((int(numbers[-1]), row))
    _group(title, sorted(ordered, key=lambda item: item[0]), payload)


def _public_file(row):
    return {key: row[key] for key in (
        "file_ref", "relative_path", "size", "mtime", "status", "series_id", "row"
    ) if key in row}


def manifest_summary(ref, payload):
    """Public overview used by both kinds of input manifest."""
    return dict(
        manifest_id=ref, group_count=len(payload["groups"]), issue_count=len(payload["issues"]),
        summary=dict(groups=payload["groups"][:20], issues=payload["issues"][:20],
                     file_count=len(payload["files"]), ignored_count=payload["ignored_count"]),
        expires_at=iso_time(payload["created_at"] + SNAPSHOT_TTL),
    )


def scan(db, root: Path, roots: tuple[Path, ...], now: float) -> dict:
    root = _absolute(root)
    payload = dict(source="files", root=str(root), created_at=now, groups=[], files=[], issues=[],
                   ignored_count=0)
    try:
        entries = _entries(root, roots)
    except OSError:
        raise StoreError("INVALID_SOURCE") from None
    directories = [name for name, info in entries if not _blocked(info) and stat.S_ISDIR(info.st_mode)]
    titles = Counter(name.strip().casefold() for name in directories)
    for name, info in entries:
        path = root / name
        if _blocked(info):
            payload["issues"].append(_issue("ACCESS_DENIED", relative_path=name))
        elif stat.S_ISDIR(info.st_mode):
            rows, problem = _scan_subtree(path, root, roots, payload)
            if not rows:
                continue
            if titles[name.strip().casefold()] > 1:
                problem = "TITLE_CONFLICT"
            if problem is None:
                try:
                    _auto_group(name, rows, payload)
                except StoreError as error:
                    problem = error.code
            if problem is not None:
                payload["issues"].extend(_issue(problem, row=row) for row in rows)
        elif stat.S_ISREG(info.st_mode) and path.suffix.lower() in _VIDEO:
            row = _record(path, root, roots, payload)
            if row is not None:
                payload["issues"].append(_issue("UNGROUPED_FILE", row=row))
        else:
            payload["ignored_count"] += 1
    payload["files"].sort(key=lambda row: (row["relative_path"].casefold(), row["relative_path"]))
    return manifest_summary(save_snapshot(db, "manifest", payload, now), payload)


def read_manifest(db, args: dict, now: float) -> dict:
    ref = args["manifest_id"]
    payload = load_snapshot(db, ref, "manifest", now)
    view = args.get("view", "groups")
    series_id = args.get("series_id")
    rows = [
        _public_file(row) if view == "files" else row for row in payload[view]
        if series_id is None or row.get("series_id") == series_id
    ]
    return dict(**page(rows, args, ref, db=db), manifest_id=ref,
                expires_at=iso_time(payload["created_at"] + SNAPSHOT_TTL))


def repair(db, args: dict, now: float) -> dict:
    ref = args["manifest_id"]
    payload = load_snapshot(db, ref, "manifest", now)
    old = manifest_summary(ref, payload)
    if payload["source"] != "files":
        return dict(**old, errors=[dict(code="INVALID_SOURCE")])
    unresolved = {row["file_ref"]: row for row in payload["files"] if row["status"] == "unresolved"}
    titles = {group["title"].casefold() for group in payload["groups"]}
    claimed = set()
    errors = []

    def claim(file_ref):
        if file_ref not in unresolved:
            raise StoreError("INVALID_FILE_REF")
        if file_ref in claimed:
            raise StoreError("DUPLICATE_FILE_REF")
        claimed.add(file_ref)
        return unresolved[file_ref]

    for position, proposed in enumerate(args["groups"]):
        title = proposed["title"].strip()
        try:
            if title.casefold() in titles:
                raise StoreError("TITLE_CONFLICT")
            ordered = sorted(proposed["episodes"], key=lambda episode: episode["index"])
            picked = [(episode["index"], claim(episode["file_ref"])) for episode in ordered]
            _group(title, picked, payload)
            titles.add(title.casefold())
        except StoreError as error:
            errors.append(dict(code=error.code, group_index=position))
    for position, file_ref in enumerate(args.get("exclude_refs", ())):
        try:
            row = claim(file_ref)
            row["status"] = "excluded"
        except StoreError as error:
            errors.append(dict(code=error.code, exclusion_index=position))
    if errors:
        return dict(**old, errors=errors)

    payload["issues"] = [issue for issue in payload["issues"] if issue.get("file_ref") not in claimed]
    # References are scoped to one snapshot, including after a repair.
    replacements = {row["file_ref"]: _id() for row in payload["files"]}
    for row in (*payload["files"], *payload["issues"]):
        if "file_ref" in row:
            row["file_ref"] = replacements[row["file_ref"]]
    for group in payload["groups"]:
        for episode in group["episodes"]:
            episode["file_ref"] = replacements[episode["file_ref"]]
    payload["created_at"] = now
    return manifest_summary(save_snapshot(db, "manifest", payload, now), payload)
