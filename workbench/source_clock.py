"""Clock checks for the staged A worker. Never retime or rewrite original media."""

import sqlite3
from collections import OrderedDict, defaultdict
from contextlib import closing, contextmanager
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from threading import Lock


def discontinuity(info, video):
    """Require BOTH a large excess over the container and an actual PTS break.

    Absolute offsets, ordinary VFR and continuous clocks with bad metadata alone
    are not evidence. Use only the streams selected by native preparation.
    """
    if not video:
        return None
    audio = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    try:
        declared = Fraction(info["format"]["duration"])
        if declared <= 0:
            return None
        tracks = [video] + ([audio] if audio else [])
        clocks = {s["index"]: [] for s in tracks}
        for frame in info["frames"]:
            if frame.get("stream_index") in clocks:
                clocks[frame["stream_index"]].append(int(frame["pts"]))
        bases = {s["index"]: Fraction(s["time_base"]) for s in tracks}
        starts = [pts[0] * bases[k] for k, pts in clocks.items()]
        span = max(pts[-1] * bases[k] for k, pts in clocks.items()) - min(starts)
        tolerance = max(2, declared / 4)
        if span <= declared + tolerance:
            return None
        gap = max(max((b - a for a, b in pairwise(pts)), default=0) * bases[k]
                  for k, pts in clocks.items())
        if gap > tolerance or max(starts) - min(starts) > declared + tolerance:
            return float(declared), float(span)
    except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        # Missing or malformed PTS are handled by the original strict decoder.
        return None


@contextmanager
def guard(enabled):
    """Install only around the dedicated worker lifetime, never in the B service."""
    if not enabled:
        yield
        return
    from auto_clip.media import output_first, prepare
    from auto_clip.media.timeline import MediaError, remaining, sha256

    native_outputs = prepare._prepare_outputs
    native_media = output_first.prepare_media
    failures = OrderedDict()
    lock = Lock()

    class ClockError(MediaError):
        def __init__(self, declared, span):
            self.evidence = (declared, span)
            super().__init__("input_invalid", f"Source clock discontinuity: {declared:.3f}s declared, "
                             f"{span:.3f}s between decoded timestamps")

    def checked_outputs(path, work, policy, deadline, digest, size, info, **options):
        if options["output_first"]:
            bad = discontinuity(info, prepare._main_video(info["streams"]))
            if bad and options.get("audit_source"):
                # This is only the packet path. Native prepare_media will retry
                # with a full frame probe before releasing audio or a proxy.
                raise MediaError("media_failed", "Verify suspect source timestamps by decoding")
            if bad and bad[1] <= options["max_source_duration_s"]:
                raise ClockError(*bad)
        return native_outputs(path, work, policy, deadline, digest, size, info, **options)

    def checked_media(path, work, policy, deadline, **options):
        digest = options.get("expected_source_hash")
        size = options.get("expected_source_size")

        def identity():
            scope = prepare._overlap_key(digest, size, options.get("snapshot_sha256"),
                                         options.get("ffprobe", "ffprobe"), options.get("ffmpeg", "ffmpeg"))
            return (scope, options.get("max_source_duration_s")) if scope else None

        key = identity() if digest and size and options.get("output_first") else None
        with lock:
            evidence = failures.get(key)
        if evidence is not None:
            remaining(deadline)
            path = Path(path)
            try:
                intact = path.stat().st_size == size and sha256(path, deadline) == digest
            except OSError:
                intact = False
            if not intact:
                raise MediaError("source_identity_changed", "Bundle source changed after submission")
            if identity() == key:
                error_type, measurements = evidence
                raise error_type(*measurements)
        try:
            return native_media(path, work, policy, deadline, **options)
        except (ClockError, prepare.SourceDurationError) as error:
            # Never store exceptions, transient tool failures or provider errors.
            if key and identity() == key:
                measurements = (error.evidence if isinstance(error, ClockError) else
                                (error.duration_ms, error.min_duration_ms, error.max_duration_ms))
                with lock:
                    failures[key] = (type(error), measurements)
                    if len(failures) > 512:
                        failures.popitem(last=False)
            raise

    prepare._prepare_outputs = checked_outputs
    output_first.prepare_media = checked_media
    try:
        yield
    finally:
        output_first.prepare_media = native_media
        prepare._prepare_outputs = native_outputs


def _groups(home, batch):
    """Expose only known issue types and episode numbers, including on older tasks."""
    path = home / "auto/data/jobs.sqlite3"
    if not path.is_file():
        return {}
    groups = defaultdict(set)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
            for key, reason in db.execute("""
                SELECT c.item_key, CASE
                  WHEN json_extract(c.payload,'$.detail') LIKE 'Source clock discontinuity:%' THEN '时间戳跳变'
                  WHEN json_extract(c.payload,'$.detail') LIKE 'Audio timestamps overlap%' THEN '音频时间戳重叠'
                  WHEN json_extract(c.payload,'$.duration_ms') > json_extract(c.payload,'$.max_duration_ms')
                    THEN '解码时长超限'
                  WHEN c.payload LIKE '%Vision provider_unavailable: Provider HTTP 400%' THEN '画面分析请求被拒绝（HTTP 400）'
                END
                FROM jobs j JOIN checkpoints c ON j.job_id=c.job_id
                WHERE coalesce(j.batch_id,j.job_id)=? AND c.stage='perception'
            """, (batch,)):
                if reason and isinstance(key, str) and key.startswith("ep-") and key[3:].isdecimal():
                    groups[reason].add(int(key[3:]))
    except sqlite3.Error:
        return {}
    return groups


def source_issues(home, batch):
    return [f"第 {'、'.join(map(str, sorted(numbers)))} 集{reason}，请核对对应原片。"
            for reason, numbers in sorted(_groups(home, batch).items())]


def previous_issues(ledger, episodes):
    """Read-only advisory for the same source bytes. Never reuse a past verdict."""
    indices = defaultdict(set)
    for ep in episodes:
        indices[ep["sha256"]].add(ep["episode_index"])
    if not indices:
        return []
    with ledger.tx(False) as db:
        matches = db.execute(f"""
            SELECT a.batch, json_extract(e.value,'$.episode_index'), json_extract(e.value,'$.sha256')
            FROM series s JOIN attempts a ON a.task=s.id
            LEFT JOIN retention r ON r.task=s.id
            JOIN json_each(s.plan,'$.episodes') e
            WHERE a.side='a' AND a.batch IS NOT NULL AND r.pruned IS NULL
              AND json_extract(e.value,'$.sha256') IN ({','.join('?' for _ in indices)})
        """, tuple(indices)).fetchall()
    previous = {}
    groups = defaultdict(set)
    for batch, old_index, digest in matches:
        if batch not in previous:
            previous[batch] = _groups(ledger.root, batch)
        for reason, numbers in previous[batch].items():
            if old_index in numbers:
                groups[reason].update(indices[digest])
    return [f"第 {'、'.join(map(str, sorted(numbers)))} 集相同素材曾出现{reason}，建议制作前核对。本次将重新检查。"
            for reason, numbers in sorted(groups.items())]
