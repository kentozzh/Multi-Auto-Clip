import itertools
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from types import SimpleNamespace as Info

import numpy as np
import pytest


def cutoff(seconds=600):
    return datetime.now(UTC) + timedelta(seconds=seconds)


STREAM = dict(codec_name="h264", profile="Constrained Baseline", pix_fmt="yuv420p",
              field_order="progressive", width=1080, height=1920, sample_aspect_ratio="1:1",
              color_range="tv", color_space="bt709", color_transfer="bt709", color_primaries="bt709",
              avg_frame_rate="30/1", r_frame_rate="30/1", time_base="1/15360", start_pts=0, has_b_frames=0, level=40)


@pytest.mark.parametrize("change", [
    dict(codec_name="hevc"), dict(profile="High"), dict(width=720), dict(field_order="tt"),
    dict(pix_fmt="yuv420p10le"), dict(sample_aspect_ratio="4:3"), dict(color_range="pc"),
    dict(color_transfer="smpte2084"), dict(color_space="bt601"), dict(tags={"rotate": "180"}),
    dict(side_data_list=[{"rotation": 90}]), dict(avg_frame_rate="29/1"), dict(start_pts=12),
    dict(r_frame_rate="0/0"), dict(has_b_frames=2),
])
def test_direct_decode_rejects_untested_color_geometry_and_timing(change):
    from workbench.decode import compatible

    assert compatible(STREAM)
    assert not compatible(STREAM | change)
    assert not compatible({})


def test_nominal_fps_is_not_sufficient_for_variable_pts():
    from workbench.decode import regular

    def row(values):
        pts = [Info(original_pts=Info(numerator=k, denominator=1)) for k in values]
        return Info(original_time_base=Info(numerator=1, denominator=15360), points=pts)

    assert regular(row([0, 512, 1024, 1536]))
    assert not regular(row([0, 511, 1024, 1536]))
    assert not regular(row([1, 513, 1025]))
    assert not regular(row([]))


@pytest.mark.parametrize("rate", [25, 30])
def test_original_one_frame_offset_is_never_shifted(rate):
    from workbench.decode import compatible, regular
    stream = dict(STREAM, start_pts=512, avg_frame_rate=f"{rate}/1", r_frame_rate=f"{rate}/1",
                  time_base=f"1/{rate*512}")
    assert compatible(stream)
    assert not compatible(dict(stream, time_base="1/90000"))
    assert not compatible(dict(stream, start_pts=1024))
    points = [Info(original_pts=Info(numerator=n, denominator=1)) for n in (512, 1024, 1536)]
    assert regular(Info(original_time_base=Info(numerator=1, denominator=rate*512), points=points))


def command():
    graph = ("[0:0]settb=expr=1/15360,trim=start_pts=15360:end_pts=46080,setpts=PTS-STARTPTS,"
             "scale=1080:1920:flags=lanczos,setsar=1,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black,"
             "fps=30,trim=duration=2.000000000000,setpts=PTS-STARTPTS[v0];"
             "[0:1]atrim=start=1:end=3,asetpts=PTS-STARTPTS[a0];"
             "[v0]concat=n=1:v=1:a=0[v];[a0]concat=n=1:v=0:a=1[a]")
    return ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y", "-copyts",
            "-seek_timestamp", "1", "-ss", "900000us", "-noaccurate_seek", "-i", "movie.mp4",
            "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-c:v", "h264_nvenc",
            "-preset", "p4", "-tune", "hq", "-rc", "vbr", "-cq", "20", "-b:v", "0",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "clip.mp4"]


def test_direct_path_preserves_time_filters_audio_and_encoding_options():
    from workbench.decode import direct

    old = command()
    new = direct(old)
    assert old == command()
    assert new[new.index("-hwaccel")+1] == "cuda"
    assert new[new.index("-pix_fmt")+1] == "cuda"
    graph = new[new.index("-filter_complex")+1]
    assert graph.startswith("[0:0]settb=expr=1/15360,trim=start_pts=15360:end_pts=46080,"
                            "setpts=PTS-STARTPTS,setsar=1,fps=30,trim=duration=2.000000000000,")
    assert graph.split(";")[1:] == old[old.index("-filter_complex")+1].split(";")[1:]
    assert new[new.index("-map"):new.index("-pix_fmt")] == old[old.index("-map"):old.index("-pix_fmt")]
    assert new[new.index("-c:a"):] == old[old.index("-c:a"):]
    assert new[new.index("-ss")+1] == "900000us"
    for src, dst in [("pad=1080", "pad=720"), ("scale=1080", "scale=720"), ("h264_nvenc", "libx264"),
                     ("yuv420p", "yuv444p"), ("fps=30", "fps=60")]:
        assert direct([s.replace(src, dst) for s in old]) is None


@pytest.mark.parametrize("case", ["success", "failed", "cancelled", "busy", "late", "unknown"])
def test_gpu_retry_only_on_tool_failure_with_original_deadline(case):
    from auto_clip.media.timeline import MediaToolError, MediaError
    from workbench.decode import dispatch

    args, calls = command(), []
    deadline = cutoff(30 if case == "late" else 600)

    def run(argv, end):
        assert end == deadline
        calls.append(argv)
        if "-hwaccel" in argv:
            if case == "failed":
                raise MediaToolError("media_failed", "device lost")
            if case == "cancelled":
                raise MediaError("media_failed", "cancel")
        return "output"

    def admit(paths, end):
        assert paths == ["movie.mp4"] and end == deadline
        if case == "unknown":
            raise OSError()
        return case != "busy"

    if case == "cancelled":
        with pytest.raises(MediaError, match="cancel"):
            dispatch(run, args, deadline, admit)
        assert len(calls) == 1
        return
    assert dispatch(run, args, deadline, admit) == "output"
    assert len(calls) == (2 if case == "failed" else 1)
    assert ("-hwaccel" in calls[0]) == (case in ("failed", "success"))
    if case != "success":
        assert calls[-1] == args


def test_group_size_is_bounded_and_restores_native_on_exit():
    from auto_clip.enhanced import frame_samples as frames
    from workbench.decode import routing

    def read(seconds):
        until = cutoff(seconds)
        values = iter((i, None, None, 0, 1, until) for i in range(70))
        first = list(frames.islice(values, 16))
        rest = list(values)
        assert [x[0] for x in first+rest] == list(range(70))
        return len(first)

    with routing(True) as job:
        assert read(600) == 16
        with job():
            assert read(600) == 48
            assert read(50) == 16
        assert read(600) == 16
    assert frames.islice is itertools.islice


def test_cache_reuses_only_verified_source_with_identical_profile(monkeypatch):
    from auto_clip.enhanced import frame_cache as cache
    from workbench.decode import routing

    cache.clear_frame_cache()
    monkeypatch.setattr(cache, "_LIMIT", 1)
    calls = []
    def fetch(key):
        def decode(times):
            calls.append(key)
            return {t: (t, np.zeros((48, 48, 3), dtype=np.int16), t+1) for t in times}
        cache.load_source(key, [Fraction(0)], decode, cutoff(), defaultdict(int))

    with routing(True) as job:
        with job():
            fetch("a")
            with job():
                fetch("b")
            fetch("a")
            assert calls == ["a", "b"]
        assert len(cache._images) <= 1
    cache.clear_frame_cache()
