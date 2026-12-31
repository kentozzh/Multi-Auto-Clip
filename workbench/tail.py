"""Remove only a proven duplicate final H.264 sample, before master publication."""

import hashlib
import os
from uuid import uuid4

import av


def _open(path):
    return av.open(str(path), format="mov", options={"protocol_whitelist": "file"})


def _candidate(media):
    if (len(media.streams.video) != 1 or len(media.streams.audio) > 1
            or len(media.streams) != 1 + len(media.streams.audio) or media.chapters()
            or any(s.codec_context.name != "aac" for s in media.streams.audio)):
        return None
    v = media.streams.video[0]
    if (v.codec_context.name != "h264" or v.format.name != "yuv420p"
            or v.start_time != 0 or not 3 <= v.frames <= 100_000
            or not v.duration or v.duration <= 0 or v.duration * v.time_base > 600
            or not v.base_rate or v.width * v.height > 4096 * 2160):
        return None
    # Most imports exit here without demuxing or decoding any frames.
    step, remainder = divmod(v.duration, v.frames - 1)
    if remainder or step <= 0 or step * v.time_base * v.base_rate != 1:
        return None
    return step


def _tail(media, step, *, duplicate):
    v = media.streams.video[0]
    last = v.duration - step
    media.seek(last - step, stream=v)
    previous = pixels = None
    for frame in media.decode(v):
        if (frame.pts is None or frame.is_corrupt or frame.rotation
                or frame.format.name != "yuv420p" or frame.pts > last):
            return None
        if previous == last:
            if not duplicate or frame.pts != last or frame.to_ndarray().tobytes() != pixels:
                return None
            duplicate = False
        elif previous is not None and frame.pts != previous + step:
            return None
        if frame.pts == last:
            pixels = frame.to_ndarray().tobytes()
        previous = frame.pts
    return pixels if not duplicate else None


def _packets(media, step, output=None):
    """Prove a complete CFR grid independent of decode order, plus one final alias."""
    v = media.streams.video[0]
    last = v.duration - step
    remaining = set(range(0, v.duration, step))
    hashes = [hashlib.sha256() for _ in media.streams]
    if output is not None:
        streams = [output.add_stream_from_template(s) for s in media.streams]
    count = 0
    audio_end = None
    for packet in media.demux():
        if not packet.size:
            continue
        if packet.is_corrupt or packet.pts is None or packet.dts is None:
            raise ValueError("Incomplete packet")
        i = packet.stream.index
        if i == v.index:
            count += 1
            if output is not None and count == v.frames and packet.pts == last and not remaining:
                continue
            if packet.pts not in remaining or packet.duration != step:
                raise ValueError("Unexpected presentation clock")
            remaining.remove(packet.pts)
        else:
            audio_end = packet.pts + packet.duration
        hashes[i].update(str((packet.pts, packet.dts, packet.duration, packet.size)).encode())
        hashes[i].update(packet)
        if output is not None:
            packet.stream = streams[i]
            output.mux(packet)
    if count != v.frames or remaining:
        raise ValueError("Incomplete video")
    return [h.digest() for h in hashes], audio_end


def audio_duration_ok(before, after, packet_end, time_base):
    # Some MP4 edit lists end just before the final complete AAC packet.
    # Never shorten a packet to reproduce a rounded track header.
    return before == after or (
        after == packet_end and 0 < (after - before) * time_base * 1000 <= 2
    )


def _identity(media):
    return [(s.type, s.codec_context.name, s.time_base, s.start_time,
             s.duration if s.type == "video" else None,
             s.codec_context.extradata) for s in media.streams]


def repair(upload):
    """Only replace the private .part file after re-reading the remuxed copy."""
    candidate = upload.with_name(uuid4().hex + ".part")
    try:
        with _open(upload) as media:
            step = _candidate(media)
            if step is None:
                return False
            pixels = _tail(media, step, duplicate=True)
            if pixels is None:
                return False
        with _open(upload) as media, av.open(str(candidate), "w", format="mp4") as output:
            identity = _identity(media)
            duration = media.streams.audio[0].duration if media.streams.audio else None
            hashes = _packets(media, step, output)
        with _open(candidate) as media:
            if _identity(media) != identity or _packets(media, step) != hashes:
                return False
            if media.streams.audio:
                audio = media.streams.audio[0]
                if not audio_duration_ok(duration, audio.duration, hashes[1] - audio.start_time, audio.time_base):
                    return False
            if _tail(media, step, duplicate=False) != pixels:
                return False
        with candidate.open("r+b") as f:
            os.fsync(f.fileno())
        os.replace(candidate, upload)
        return True
    except (av.FFmpegError, OSError, ValueError, ArithmeticError, TypeError, AttributeError):
        # Keep the original bytes for normal validation by both engines.
        return False
    finally:
        candidate.unlink(missing_ok=True)
