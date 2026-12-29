"""Single publication location shared by both native workers and the desk."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from .contracts import identifier
from .intake import Gate, safe
from .portable import output_path


METHODS = {"enhanced": "混剪", "highlight": "高光", "prefixed": "高光接原片"}


def output_root(home):
    home = home.resolve()
    # The installed desk is under <project>/runtime/host13/runtime/desk-v1.
    # Keep isolated test deployments separate from the production library.
    if (home.parts[-4:-1] == ("runtime", "host13", "runtime")
            and home.name in ("desk-v1", "desk-v1-cpu")):
        home = home.parents[3]
    root = home / "output"
    if root.resolve() != root:
        raise Gate("output 目录不能重定向")
    return root


def directory(root, title, variant=None):
    path = root / safe(title[:80])
    if variant is not None:
        path /= METHODS[variant]
    if path.resolve() != path:
        raise Gate("成片目录无效")
    return path


_TITLE = "coalesce(json_extract(p.plan,'$.title'), json_extract(s.plan,'$.title'))"
_SERIES = "FROM series s LEFT JOIN series p ON p.id=json_extract(s.plan,'$.focus.parent')"


def local_path(home, job, key=None):
    """A local remake has no native submission. Resolve it by its child task."""
    identifier(job)
    with closing(sqlite3.connect((home / "control.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        if not key:
            row = db.execute("SELECT task FROM attempts WHERE batch=? AND side='b'", (job,)).fetchone()
            if not row:
                raise Gate("未找到单条重做记录")
            key = row[0]
        row = db.execute(
            f"""SELECT {_TITLE}, json_extract(s.plan,'$.focus.variant'), json_extract(s.plan,'$.focus.label')
                {_SERIES} WHERE s.id=?""", (identifier(key),)
        ).fetchone()
        if not row or row[1] not in ("highlight", "prefixed"):
            raise Gate("未找到高光重做记录")
        title, variant, label = row
    group = directory(output_root(home), title, variant)
    path = group / f"高光{int(label)}-{variant}-{job}.mp4"
    if path.resolve() != path:
        raise Gate("重做文件路径无效")
    return path


def reserve(home, side, batch, job, variant, rank, filename):
    """Persist the choice across retries, even before a native checkpoint commits."""
    root = output_root(home)
    with closing(sqlite3.connect((home / "control.sqlite3").as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(f"""SELECT {_TITLE} {_SERIES} JOIN attempts a ON a.task=s.id
            WHERE a.side=? AND a.batch=? ORDER BY a.id DESC LIMIT 1""", (side, batch)).fetchone()
        if not row:
            raise Gate("找不到成片所属的工作台批次")
        group = directory(root, row[0], variant)
        group.mkdir(parents=True, exist_ok=True)
        key = (side, identifier(job), variant, rank)
        saved = db.execute("SELECT name FROM output_names WHERE side=? AND job=? AND variant=? AND rank=?",
                           key).fetchone()
        if saved:
            target = root / saved[0]
        else:
            name = filename(group.parent.name)
            target = group / name
            suffix = 0
            while target.exists() or db.execute("SELECT 1 FROM output_names WHERE name=?",
                                                (target.relative_to(root).as_posix(),)).fetchone():
                suffix += 1
                target = group / f"{Path(name).stem}-{job[:8]}-{suffix}.mp4"
            db.execute("INSERT INTO output_names VALUES(?,?,?,?,?)",
                       (*key, target.relative_to(root).as_posix()))
        if target.parent != group or target.resolve() != target or target.suffix != ".mp4":
            raise Gate("成片路径无效")
        return target


def published(home, side, job, value):
    """Old native manifests are immutable. Resolve them only via a matching desk receipt."""
    if not value:
        return None
    path = output_path(home, value)
    root = output_root(home)
    if not path.is_relative_to(root):
        address = f"/jobs/{identifier(job)}/artifacts/clip.mp4" if side == "a" else f"/episodes/{identifier(job)}/outputs/*"
        with closing(sqlite3.connect((home / "control.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute(f"""SELECT {_TITLE}, f.archive {_SERIES}
                JOIN attempts a ON a.task=s.id JOIN files f ON f.attempt_id=a.id
                WHERE a.side=? AND f.path GLOB ?""", (side, address)).fetchall()
        matches = [directory(root, title) / name for title, name in rows
                   if Path(name).name == path.name and len(Path(name).parts) == 2]
        if len(matches) != 1:
            return None
        path = matches[0]
    methods = ("混剪",) if side == "a" else ("高光", "高光接原片")
    if (path.parent.parent.parent == root and path.parent.name in methods
            and path.suffix == ".mp4" and path.resolve() == path and path.is_file()):
        return path
    return None


def install_a(store, home):
    from auto_clip.jobs.exports import clip_filename

    def export_path(db, job, used_ids, *, allocate=True):
        if allocate:
            return reserve(home, "a", job.batch_id or job.job_id, job.job_id, "enhanced", 0,
                           lambda title: clip_filename(title, job.bundle, used_ids))
        info = next(f for f in job.manifest["files"] if f["name"] == "clip.mp4")
        path = published(home, "a", job.job_id, info["path"])
        if not path:
            raise FileNotFoundError(job.job_id)
        return path

    def video_url(job_id, recorded_path):
        if published(home, "a", job_id, recorded_path):
            return f"/jobs/{job_id}/artifacts/clip.mp4"
        return None

    store.finished_root = output_root(home)
    store._export_path = export_path
    store._video_url = video_url


def install_b(web, home):
    from clipper.exports import clip_filename
    from clipper.store import published_file

    class OutputStore(web.Store):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.finished_root = output_root(home)

        def deliver(self, job, staged, item, rank, variant, multiple, previous=None):
            if (not job.folder or variant not in job.variants or staged.parent != job.workdir
                    or staged.resolve(strict=True) != staged or not staged.is_file()):
                raise Gate("无效的高光渲染来源")
            target = reserve(home, "b", job.batch_id, job.id, variant, rank,
                             lambda title: clip_filename(title, job.first_index, len(job.names),
                                                         item, rank, variant, multiple=multiple,
                                                         dual=len(job.variants) > 1))
            try:
                if os.name == "nt":
                    return staged.rename(target)
                os.link(staged, target)
            except FileExistsError:
                if published_file(staged)["sha256"] != published_file(target)["sha256"]:
                    raise
            staged.unlink()
            return target

        def _output_file(self, batch_id, job_id, value, folder):
            try:
                path = published(home, "b", job_id, value)
                if path and (s := path.stat()).st_size:
                    return path, [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]
            except (OSError, RuntimeError, ValueError):
                pass
            return None

    web.Store = OutputStore
