import os
import subprocess

import pytest

from workbench.batch_store import StoreError
from workbench.ledger import Ledger


def test_one_level_and_repair(tmp_path):
    from workbench import manifest

    db = Ledger(tmp_path / "ledger")
    allowed = tmp_path / "allowed"
    root = allowed / "source"
    root.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def put(name, base=root):
        member = base / name
        member.parent.mkdir(parents=True, exist_ok=True)
        member.write_bytes(b"synthetic")
        return member

    for name in ("Drama/EP10.MOV", "Drama/EP09.mp4", "Spaced/EP01.mp4",
                 " Spaced/EP02.mp4", "NoNumber/extra.mov", "Gaps/EP1.mp4", "Gaps/EP3.mp4",
                 "Repeat/EP1.mp4", "Repeat/EP1.mov", "Top/EP4.mp4", "Top/Depth/EP5.mp4",
                 "mixed.MP4", "ignored.txt"):
        put(name)
    corrected = put("nested/first.mp4", elsewhere)
    target = put("Replaced/EP1.mp4")

    snap = manifest.scan(db, root, (allowed,), 0)
    ref = snap["manifest_id"]

    def view(kind, **options):
        return manifest.read_manifest(db, dict(manifest_id=ref, view=kind, **options), 1)

    original = view("groups")["items"]
    replacement = next(g for g in original if g["title"] == "Replaced")
    drama = next(g for g in original if g["title"] == "Drama")
    assert {g["title"] for g in original} == {"Drama", "Replaced"}
    assert [e["index"] for e in drama["episodes"]] == [9, 10]
    rows = {f["relative_path"]: f for f in view("files")["items"]}
    assert view("files", series_id=drama["series_id"])["items"] == [
        rows["Drama/EP09.mp4"], rows["Drama/EP10.MOV"]
    ]
    assert view("issues", limit=1)["next_cursor"]
    assert all("identity" not in f for f in rows.values())
    assert rows["Top/Depth/EP5.mp4"]["status"] == "unresolved"
    assert rows["Top/EP4.mp4"]["status"] == "unresolved"
    assert snap["summary"]["ignored_count"] == 1
    assert len(view("issues")["items"]) >= 9
    with pytest.raises(StoreError, match="ACCESS_DENIED"):
        manifest.scan(db, allowed / ".." / "elsewhere", (allowed,), 0)

    def repair(episodes, exclude=(), title="Fixed"):
        return manifest.repair(db, dict(
            manifest_id=ref,
            groups=[dict(title=title, episodes=[dict(index=i, file_ref=r) for i, r in episodes])],
            exclude_refs=list(exclude),
        ), 2)

    mixed = rows["mixed.MP4"]["file_ref"]
    deep = rows["Top/Depth/EP5.mp4"]["file_ref"]
    sibling = manifest.scan(db, root, (allowed,), 1)["manifest_id"]
    sibling_rows = manifest.read_manifest(db, dict(manifest_id=sibling, view="files"), 1)
    foreign = next(f["file_ref"] for f in sibling_rows["items"] if f["relative_path"] == "mixed.MP4")
    fail_cases = [
        repair([(0, foreign)]),
        repair([(0, mixed), (1, mixed)]),
        repair([(0, mixed)], [mixed]),
        repair([(0, mixed), (2, deep)]),
        repair([(0, replacement["episodes"][0]["file_ref"])]),
        repair([(0, mixed)], title=" Drama "),
    ]
    for bad in fail_cases:
        assert bad["manifest_id"] == ref
        assert bad["errors"]
    assert view("groups")["items"] == original

    fixed = repair([(7, mixed)], [deep])
    assert fixed["manifest_id"] != ref
    assert fixed["group_count"] == 3
    assert view("groups")["items"] == original
    new_rows = manifest.read_manifest(db, dict(manifest_id=fixed["manifest_id"], view="files"), 3)
    updated = {f["relative_path"]: f for f in new_rows["items"]}
    assert updated["Top/Depth/EP5.mp4"]["status"] == "excluded"
    assert updated["Top/EP4.mp4"]["file_ref"] != rows["Top/EP4.mp4"]["file_ref"]

    identity = manifest.check_file(target, (allowed,), None)
    with manifest.open_file(target, (allowed,), identity) as stream:
        assert stream.read() == b"synthetic"
    original_time = target.stat()
    alt = put("replacement.tmp")
    os.utime(alt, ns=(original_time.st_atime_ns, original_time.st_mtime_ns))
    alt.replace(target)
    with pytest.raises(StoreError, match="SOURCE_CHANGED"):
        manifest.check_file(target, (allowed,), identity)

    target.unlink()
    target.parent.rmdir()
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(target.parent), str(corrected.parent)],
                       check=True, capture_output=True)
    else:
        target.parent.symlink_to(corrected.parent, target_is_directory=True)
    with pytest.raises(StoreError, match="SOURCE_CHANGED"):
        manifest.check_file(target.parent / corrected.name, (allowed,), identity)
    after = manifest.scan(db, root, (allowed,), 4)
    after_files = manifest.read_manifest(db, dict(manifest_id=after["manifest_id"], view="files"), 5)
    assert "Replaced/first.mp4" not in {f["relative_path"] for f in after_files["items"]}


@pytest.mark.skipif(os.name != "nt", reason="Windows handle-sharing semantics")
def test_open_file_pins_windows_source(tmp_path, monkeypatch):
    from workbench import manifest

    allowed = tmp_path / "allowed"
    side = allowed / "side"
    side.mkdir(parents=True)
    video = side / "EP1.mp4"
    video.write_bytes(b"original")
    identity = manifest.check_file(video, (allowed,), None)

    def forbid_path_open(*args, **kwargs):
        pytest.fail("source reopened by pathname")

    monkeypatch.setattr(type(video), "open", forbid_path_open)
    with manifest.open_file(video, (allowed,), identity) as source:
        with pytest.raises(PermissionError), open(video, "r+b"):
            pass
        with pytest.raises(PermissionError):
            video.rename(side / "renamed.mp4")
        with pytest.raises(PermissionError):
            side.rename(allowed / "renamed")
        assert source.read() == b"original"

    video.rename(side / "renamed.mp4")
    side.rename(allowed / "renamed")
