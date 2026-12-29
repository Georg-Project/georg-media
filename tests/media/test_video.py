# SPDX-License-Identifier: AGPL-3.0-only
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from georg.core.types import ServiceBoundaries
from georg.media import video as video_module
from georg.media.video import (
    VideoChapter,
    VideoClip,
    VideoEncodingProfile,
    VideoReadingSpan,
    _drawtext_available,
    _serif_font,
    format_youtube_chapters,
    plan_video_segments,
    render_video,
)

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def make_video(
    path: Path,
    seconds: float,
    *,
    size: str = "320x180",
    rate: int = 15,
    freq: int = 440,
    audio: bool = True,
) -> Path:
    args = [
        "ffmpeg",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=duration={seconds}:size={size}:rate={rate}",
    ]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=44100:duration={seconds}"]
    args += ["-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if audio:
        args += ["-c:a", "aac"]
    subprocess.run([*args, str(path)], check=True)  # fmt: skip
    return path


def boundaries() -> ServiceBoundaries:
    return ServiceBoundaries(
        service_start_ms=0, sermon_start_ms=2500, sermon_end_ms=5000, service_end_ms=6000
    )


def profile() -> VideoEncodingProfile:
    return VideoEncodingProfile(
        width=320, height=180, fps=15, video_bitrate_kbps=300, audio_bitrate_kbps=64
    )


def ffprobe_streams(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    return json.loads(out)


# --- pure planner tests -----------------------------------------------------


def plan_kwargs() -> dict:
    return {"parts": [Path("a.mp4")], "part_durations_ms": [6000]}


def test_plan_sermon_only() -> None:
    plan = plan_video_segments("sermon_only", boundaries(), **plan_kwargs())
    assert [s.kind for s in plan.segments] == ["sermon"]
    assert plan.segments[0].duration_ms == 2500
    assert plan.chapters == (VideoChapter(start_ms=0, title="Sermon"),)


def test_plan_sermon_only_with_intro_outro() -> None:
    plan = plan_video_segments(
        "sermon_only",
        boundaries(),
        **plan_kwargs(),
        intro=VideoClip(path=Path("intro.mp4"), duration_ms=1000),
        outro=VideoClip(path=Path("outro.mp4"), duration_ms=800),
    )
    assert [s.kind for s in plan.segments] == ["intro", "sermon", "outro"]
    assert [(c.start_ms, c.title) for c in plan.chapters] == [
        (0, "Intro"),
        (1000, "Sermon"),
        (3500, "Outro"),
    ]
    assert plan.total_duration_ms == 4300


def test_plan_sermon_and_readings_sorts_chronologically() -> None:
    readings = [
        VideoReadingSpan(label="Psalm 85", start_ms=1000, end_ms=2000),
        VideoReadingSpan(label="Isaiah 40:1-11", start_ms=200, end_ms=900),
    ]
    plan = plan_video_segments(
        "sermon_and_readings", boundaries(), **plan_kwargs(), readings=readings
    )
    assert [s.kind for s in plan.segments] == ["reading", "reading", "sermon"]
    assert [(c.start_ms, c.title) for c in plan.chapters] == [
        (0, "Isaiah 40:1-11"),
        (700, "Psalm 85"),
        (1700, "Sermon"),
    ]
    assert plan.segments[0].reading is readings[1]


def test_plan_sermon_and_readings_requires_readings() -> None:
    with pytest.raises(ValueError, match="at least one reading"):
        plan_video_segments("sermon_and_readings", boundaries(), **plan_kwargs())


def test_plan_rejects_unsupported_mode() -> None:
    with pytest.raises(ValueError, match="unsupported video mode"):
        plan_video_segments("full_service", boundaries(), **plan_kwargs())  # type: ignore[arg-type]


def test_render_rejects_unsupported_mode(tmp_path: Path) -> None:
    src = make_video(tmp_path / "src.mp4", 6)
    with pytest.raises(ValueError, match="unsupported video mode"):
        render_video([src], "full_service", boundaries(), tmp_path / "out.mp4", profile=profile())  # type: ignore[arg-type]


def test_plan_chapter_title_defaults_to_label_and_override() -> None:
    readings = [
        VideoReadingSpan(label="Old Testament Reading", start_ms=100, end_ms=600),
        VideoReadingSpan(
            label="x", start_ms=700, end_ms=1200, chapter_title="Epistle", overlay_text="Romans 5"
        ),
    ]
    plan = plan_video_segments(
        "sermon_and_readings", boundaries(), **plan_kwargs(), readings=readings
    )
    assert [c.title for c in plan.chapters] == ["Old Testament Reading", "Epistle", "Sermon"]


def test_plan_splits_range_across_parts() -> None:
    b = ServiceBoundaries(
        service_start_ms=0, sermon_start_ms=5000, sermon_end_ms=8000, service_end_ms=12000
    )
    plan = plan_video_segments(
        "sermon_only", b, parts=[Path("p1.mp4"), Path("p2.mp4")], part_durations_ms=[6000, 6000]
    )
    pieces = plan.segments[0].pieces
    assert len(pieces) == 2
    assert (pieces[0].path, pieces[0].start_ms, pieces[0].end_ms) == (Path("p1.mp4"), 5000, 6000)
    assert (pieces[1].path, pieces[1].start_ms, pieces[1].end_ms) == (Path("p2.mp4"), 0, 2000)
    assert plan.segments[0].duration_ms == 3000


def test_plan_rejects_range_beyond_source() -> None:
    b = ServiceBoundaries(
        service_start_ms=0, sermon_start_ms=1000, sermon_end_ms=9000, service_end_ms=9000
    )
    with pytest.raises(ValueError, match="exceeds source duration"):
        plan_video_segments("sermon_only", b, **plan_kwargs())


def test_plan_first_chapter_at_zero() -> None:
    plan = plan_video_segments("sermon_only", boundaries(), **plan_kwargs())
    assert plan.chapters[0].start_ms == 0


def test_format_youtube_chapters() -> None:
    chapters = [
        VideoChapter(start_ms=0, title="Intro"),
        VideoChapter(start_ms=65_000, title="Sermon"),
        VideoChapter(start_ms=3_661_000, title="Outro"),
    ]
    assert format_youtube_chapters(chapters) == "0:00 Intro\n1:05 Sermon\n1:01:01 Outro"


def test_reading_span_validation() -> None:
    with pytest.raises(ValueError):
        VideoReadingSpan(label="x", start_ms=500, end_ms=500)


# --- ffmpeg integration tests -----------------------------------------------


def test_render_sermon_only(tmp_path: Path) -> None:
    src = make_video(tmp_path / "src.mp4", 6)
    out = tmp_path / "out.mp4"
    result = render_video([src], "sermon_only", boundaries(), out, profile=profile())
    assert result.width == 320 and result.height == 180 and result.fps == 15
    assert abs(result.duration_ms - 2500) < 200
    assert result.size_bytes == out.stat().st_size


def assert_valid_mp4(path: Path, *, width: int, height: int, fps: int) -> None:
    data = ffprobe_streams(path)
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    audio = next(s for s in data["streams"] if s["codec_type"] == "audio")
    assert video["codec_name"] == "h264"
    assert video["pix_fmt"] == "yuv420p"
    assert video["width"] == width and video["height"] == height
    num, den = video["avg_frame_rate"].split("/")
    assert round(int(num) / int(den)) == fps
    assert audio["codec_name"] == "aac"
    raw = path.read_bytes()
    assert 0 < raw.find(b"moov") < raw.find(b"mdat"), "faststart: moov must precede mdat"


def test_render_sermon_and_readings_full_assembly(tmp_path: Path) -> None:
    src = make_video(tmp_path / "src.mp4", 6)
    intro = make_video(tmp_path / "intro.mp4", 1, size="160x120", rate=24, freq=660)
    outro = make_video(tmp_path / "outro.mp4", 1, freq=220)
    readings = [
        VideoReadingSpan(label="Isaiah 40:1\u201311", start_ms=200, end_ms=900),
        VideoReadingSpan(label="Psalm 85", start_ms=1000, end_ms=2000),
    ]
    out = tmp_path / "out.mp4"
    result = render_video(
        [src],
        "sermon_and_readings",
        boundaries(),
        out,
        readings=readings,
        intro=intro,
        outro=outro,
        profile=profile(),
    )
    # 1000 intro + 700 + 1000 readings + 2500 sermon + 1000 outro
    assert abs(result.duration_ms - 6200) < 400
    assert_valid_mp4(out, width=320, height=180, fps=15)
    assert [c.title for c in result.chapters] == [
        "Intro",
        "Isaiah 40:1\u201311",
        "Psalm 85",
        "Sermon",
        "Outro",
    ]


def test_render_multipart_cut_spanning_boundary(tmp_path: Path) -> None:
    part1 = make_video(tmp_path / "p1.mp4", 6, freq=440)
    part2 = make_video(tmp_path / "p2.mp4", 6, freq=550)
    b = ServiceBoundaries(
        service_start_ms=0, sermon_start_ms=5000, sermon_end_ms=8000, service_end_ms=12000
    )
    out = tmp_path / "out.mp4"
    result = render_video([part1, part2], "sermon_only", b, out, profile=profile())
    assert abs(result.duration_ms - 3000) < 300


def test_render_multipart_uses_audio_stream_timeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    part1 = tmp_path / "mismatch.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=duration=2:size=320x180:rate=15",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(part1)],
        check=True,
    )  # fmt: skip
    part2 = make_video(tmp_path / "part2.mp4", 1.5, freq=550)
    real_plan = video_module.plan_video_segments
    plans = []

    def capture_plan(*args, **kwargs):  # type: ignore[no-untyped-def]
        plan = real_plan(*args, **kwargs)
        plans.append(plan)
        return plan

    monkeypatch.setattr(video_module, "plan_video_segments", capture_plan)
    b = ServiceBoundaries(
        service_start_ms=0, sermon_start_ms=900, sermon_end_ms=1600, service_end_ms=2500
    )
    render_video(
        [part1, part2],
        "sermon_only",
        b,
        tmp_path / "out.mp4",
        profile=profile(),
    )
    [plan] = plans
    assert [piece.duration_ms for piece in plan.segments[0].pieces] == [123, 577]


def test_render_multipart_accepts_cut_in_aac_decoder_tail(tmp_path: Path) -> None:
    part1 = make_video(tmp_path / "tail1.mp4", 1, freq=440)
    part2 = make_video(tmp_path / "tail2.mp4", 1, freq=550)
    b = ServiceBoundaries(
        service_start_ms=0, sermon_start_ms=100, sermon_end_ms=2040, service_end_ms=2040
    )
    prof = VideoEncodingProfile(
        width=320,
        height=180,
        fps=15,
        video_bitrate_kbps=300,
        audio_bitrate_kbps=64,
        target_lufs=None,
        transition_fade_ms=0,
        edge_fade_ms=0,
    )
    result = render_video([part1, part2], "sermon_only", b, tmp_path / "out.mp4", profile=prof)
    assert result.duration_ms > 1_800


def test_render_audioless_intro_gets_silence(tmp_path: Path) -> None:
    src = make_video(tmp_path / "src.mp4", 6)
    intro = make_video(tmp_path / "intro.mp4", 1, audio=False)
    out = tmp_path / "out.mp4"
    result = render_video([src], "sermon_only", boundaries(), out, intro=intro, profile=profile())
    assert abs(result.duration_ms - 3500) < 300
    data = ffprobe_streams(out)
    assert any(s["codec_type"] == "audio" for s in data["streams"])


def test_render_overlay_badge(tmp_path: Path) -> None:
    if not (_drawtext_available() and _serif_font()):
        pytest.skip("drawtext or serif font unavailable")
    src = make_video(tmp_path / "src.mp4", 6)
    readings = [
        VideoReadingSpan(
            label="Isaiah 40:1-11", start_ms=200, end_ms=1200, overlay_text="Isaiah 40:1-11"
        )
    ]
    out = tmp_path / "out.mp4"
    result = render_video(
        [src],
        "sermon_and_readings",
        boundaries(),
        out,
        readings=readings,
        profile=profile(),
    )
    assert_valid_mp4(out, width=320, height=180, fps=15)
    assert result.chapters[0].title == "Isaiah 40:1-11"


def test_render_badge_disabled_never_fails(tmp_path: Path) -> None:
    src = make_video(tmp_path / "src.mp4", 6)
    readings = [
        VideoReadingSpan(label="r", start_ms=200, end_ms=1200, overlay_text="Isaiah 40:1-11")
    ]
    prof = VideoEncodingProfile(
        width=320,
        height=180,
        fps=15,
        video_bitrate_kbps=300,
        audio_bitrate_kbps=64,
        draw_overlay_badges=False,
    )
    out = tmp_path / "out.mp4"
    render_video([src], "sermon_and_readings", boundaries(), out, readings=readings, profile=prof)
    assert out.stat().st_size > 0


def test_render_hard_cuts_without_fades(tmp_path: Path) -> None:
    src = make_video(tmp_path / "src.mp4", 6)
    prof = VideoEncodingProfile(
        width=320,
        height=180,
        fps=15,
        video_bitrate_kbps=300,
        audio_bitrate_kbps=64,
        transition_fade_ms=0,
        edge_fade_ms=0,
        target_lufs=None,
    )
    out = tmp_path / "out.mp4"
    result = render_video([src], "sermon_only", boundaries(), out, profile=prof)
    assert abs(result.duration_ms - 2500) < 200


def test_render_badge_with_apostrophe_percent_colon(tmp_path: Path) -> None:
    if not (_drawtext_available() and _serif_font()):
        pytest.skip("drawtext or serif font unavailable")
    src = make_video(tmp_path / "src.mp4", 6)
    readings = [
        VideoReadingSpan(
            label="r",
            start_ms=200,
            end_ms=1200,
            overlay_text="St. Peter's 100% certain: Acts 2:14",
        )
    ]
    out = tmp_path / "out.mp4"
    render_video(
        [src], "sermon_and_readings", boundaries(), out, readings=readings, profile=profile()
    )
    assert_valid_mp4(out, width=320, height=180, fps=15)


def test_render_preserves_av_sync_offset(tmp_path: Path) -> None:
    src = tmp_path / "offset.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=duration=2:size=320x180:rate=15",
         "-itsoffset", "0.4", "-f", "lavfi", "-i", "sine=frequency=440:duration=1.6",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)],
        check=True,
    )  # fmt: skip
    b = ServiceBoundaries(
        service_start_ms=0, sermon_start_ms=100, sermon_end_ms=1800, service_end_ms=2000
    )
    prof = VideoEncodingProfile(
        width=320,
        height=180,
        fps=15,
        video_bitrate_kbps=300,
        audio_bitrate_kbps=64,
        target_lufs=None,
        transition_fade_ms=0,
        edge_fade_ms=0,
    )
    out = tmp_path / "out.mp4"
    render_video([src], "sermon_only", b, out, profile=prof)
    data = ffprobe_streams(out)
    starts = {s["codec_type"]: float(s["start_time"]) for s in data["streams"]}
    # input audio trails video by ~376 ms; the cut starts at 100 ms, so the
    # output audio must trail by ~276 ms, never collapse to zero.
    assert starts["audio"] - starts["video"] > 0.15


def test_render_letterboxes_non_square_pixels(tmp_path: Path) -> None:
    src = tmp_path / "nonsq.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=duration=1:size=320x180:rate=15",
         "-vf", "setsar=2/1",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src)],
        check=True,
    )  # fmt: skip
    b = ServiceBoundaries(
        service_start_ms=0, sermon_start_ms=0, sermon_end_ms=900, service_end_ms=1000
    )
    prof = VideoEncodingProfile(
        width=320,
        height=180,
        fps=15,
        video_bitrate_kbps=300,
        audio_bitrate_kbps=64,
        target_lufs=None,
        transition_fade_ms=0,
        edge_fade_ms=0,
    )
    out = tmp_path / "out.mp4"
    render_video([src], "sermon_only", b, out, profile=prof)
    frame = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(out),
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    rows = [frame[y * 320 : (y + 1) * 320] for y in range(180)]
    # sar 2:1 makes the display aspect 32:9: letterboxed with black bars.
    assert max(rows[5]) < 30, "top bar should be black"
    assert max(rows[174]) < 30, "bottom bar should be black"
    assert max(rows[90]) > 100, "picture should fill the middle row"


def test_chapters_frame_aligned(tmp_path: Path) -> None:
    src = make_video(tmp_path / "src.mp4", 6)
    intro = make_video(tmp_path / "intro.mp4", 1)
    out = tmp_path / "out.mp4"
    result = render_video([src], "sermon_only", boundaries(), out, intro=intro, profile=profile())
    # every chapter position must be a whole number of output frames
    for chapter in result.chapters:
        assert (
            chapter.start_ms * 15 % 1000 == 0
            or abs(chapter.start_ms * 15 / 1000 - round(chapter.start_ms * 15 / 1000)) < 0.01
        )
    assert result.chapters[0].start_ms == 0


# --- service-span trim tests (ADR 0011 section 2) ---------------------------

from georg.media.video import trim_service_video  # noqa: E402


def make_tone_video(
    path: Path,
    seconds: float,
    *,
    tone_start: float = 0.0,
    size: str = "320x180",
    rate: int = 30,
    gop: int = 60,
    extra: list[str] | None = None,
) -> Path:
    """Video whose audio is silent before `tone_start` and a 440 Hz tone after."""
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc2=duration={seconds}:size={size}:rate={rate}",
         "-f", "lavfi", "-i",
         f"aevalsrc=if(gt(t\\,{tone_start})\\,sin(440*2*PI*t)\\,0):s=44100:d={seconds}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", str(gop),
         "-c:a", "aac", *(extra or []), str(path)],
        check=True,
    )  # fmt: skip
    return path


def voiced_ms(path: Path) -> int:
    """Milliseconds of non-silent audio in `path`, measured on decoded PCM."""
    raw = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(path),
         "-vn", "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "8000", "-"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    import struct

    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    window = 80  # 10 ms at 8 kHz
    voiced = 0
    for i in range(0, len(samples) - window, window):
        if max(abs(s) for s in samples[i : i + window]) > 500:
            voiced += 1
    return voiced * 10


def test_trim_lossless_fast_path(tmp_path: Path) -> None:
    src = make_tone_video(tmp_path / "src.mp4", 6, tone_start=3.0)
    out = tmp_path / "out.mp4"
    result = trim_service_video([src], 3000, 5000, out, profile="compact")
    assert result.used_stream_copy is True
    assert result.profile == "compact"
    data = ffprobe_streams(out)
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    assert video["codec_name"] == "h264"
    raw = out.read_bytes()
    assert 0 < raw.find(b"moov") < raw.find(b"mdat"), "faststart: moov must precede mdat"
    # keyframe snap-back may extend the head but never clip the requested span
    assert result.duration_ms >= 2000 - 100
    # the tone runs the full span: clipping at service_start would shorten it
    assert voiced_ms(out) >= 1800


def test_trim_reencode_oversized_resolution(tmp_path: Path) -> None:
    src = make_tone_video(tmp_path / "big.mp4", 6, tone_start=1.0, size="1920x1080")
    out = tmp_path / "out.mp4"
    result = trim_service_video([src], 1000, 4000, out, profile="compact")
    assert result.used_stream_copy is False
    assert_valid_mp4(out, width=1280, height=720, fps=30)
    assert abs(result.duration_ms - 3000) < 300


def test_trim_reencode_high_bitrate(tmp_path: Path) -> None:
    src = tmp_path / "hot.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=duration=4:size=320x180:rate=30",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-b:v", "8000k", "-minrate", "8000k",
         "-maxrate", "8000k", "-bufsize", "4000k",
         "-c:a", "aac", str(src)],
        check=True,
    )  # fmt: skip
    out = tmp_path / "out.mp4"
    result = trim_service_video([src], 1000, 3000, out, profile="compact")
    assert result.used_stream_copy is False
    assert_valid_mp4(out, width=1280, height=720, fps=30)


def test_trim_multipart_span_reencodes_and_concatenates(tmp_path: Path) -> None:
    part1 = make_tone_video(tmp_path / "p1.mp4", 4, tone_start=0.0)
    part2 = make_tone_video(tmp_path / "p2.mp4", 4, tone_start=0.0)
    out = tmp_path / "out.mp4"
    result = trim_service_video([part1, part2], 3000, 6000, out, profile="compact")
    assert result.used_stream_copy is False
    assert abs(result.duration_ms - 3000) < 400
    data = ffprobe_streams(out)
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    assert video["width"] == 1280 and video["height"] == 720
    # tone is continuous across the splice at the part boundary
    assert voiced_ms(out) >= 2600


def test_trim_multipart_within_one_part_uses_copy(tmp_path: Path) -> None:
    part1 = make_tone_video(tmp_path / "p1.mp4", 4)
    part2 = make_tone_video(tmp_path / "p2.mp4", 4)
    out = tmp_path / "out.mp4"
    result = trim_service_video([part1, part2], 500, 2000, out, profile="compact")
    assert result.used_stream_copy is True
    assert result.duration_ms >= 1500 - 100


def test_trim_rejects_inverted_bounds(tmp_path: Path) -> None:
    src = make_tone_video(tmp_path / "src.mp4", 4)
    with pytest.raises(ValueError, match="greater than"):
        trim_service_video([src], 3000, 3000, tmp_path / "out.mp4")
    with pytest.raises(ValueError, match="greater than"):
        trim_service_video([src], 3000, 1000, tmp_path / "out.mp4")


def test_trim_rejects_out_of_range(tmp_path: Path) -> None:
    src = make_tone_video(tmp_path / "src.mp4", 4)
    with pytest.raises(ValueError, match="exceeds source duration"):
        trim_service_video([src], 1000, 9000, tmp_path / "out.mp4")


def test_trim_rejects_audio_only_input(tmp_path: Path) -> None:
    src = tmp_path / "audio.m4a"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-c:a", "aac", str(src)],
        check=True,
    )  # fmt: skip
    with pytest.raises(ValueError, match="no video stream"):
        trim_service_video([src], 500, 2000, tmp_path / "out.mp4")


def test_trim_rejects_unknown_profile(tmp_path: Path) -> None:
    src = make_tone_video(tmp_path / "src.mp4", 4)
    with pytest.raises(ValueError, match="unknown service archive profile"):
        trim_service_video([src], 500, 2000, tmp_path / "out.mp4", profile="ultra")


def test_trim_copy_selects_checked_tracks(tmp_path: Path) -> None:
    """Multi-track input: the copy must carry the first AAC track, never AC-3."""
    src = tmp_path / "multi.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=duration=4:size=320x180:rate=30",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4",
         "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=44100:duration=4",
         "-map", "0:v", "-map", "1:a", "-map", "2:a",
         "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a:0", "aac", "-c:a:1", "ac3",
         "-disposition:a:0", "0", "-disposition:a:1", "default",
         str(src)],
        check=True,
    )  # fmt: skip
    out = tmp_path / "out.mp4"
    result = trim_service_video([src], 500, 2500, out, profile="compact")
    assert result.used_stream_copy is True
    data = ffprobe_streams(out)
    audios = [s for s in data["streams"] if s["codec_type"] == "audio"]
    videos = [s for s in data["streams"] if s["codec_type"] == "video"]
    assert len(videos) == 1 and len(audios) == 1
    assert audios[0]["codec_name"] == "aac"


def test_trim_cover_art_input_reencodes(tmp_path: Path) -> None:
    """Cover-art/second-video inputs fall off the fast path instead of miscopying."""
    cover = tmp_path / "cover.jpg"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "color=red:size=64x64:duration=0.1",
         "-frames:v", "1", str(cover)],
        check=True,
    )  # fmt: skip
    body = make_tone_video(tmp_path / "body.mp4", 4)
    src = tmp_path / "with_cover.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-i", str(body), "-i", str(cover),
         "-map", "0:v", "-map", "0:a", "-map", "1:v",
         "-c", "copy", "-c:v:1", "mjpeg",
         "-disposition:v:1", "attached_pic",
         str(src)],
        check=True,
    )  # fmt: skip
    out = tmp_path / "out.mp4"
    result = trim_service_video([src], 500, 2500, out, profile="compact")
    assert result.used_stream_copy is False
    data = ffprobe_streams(out)
    videos = [s for s in data["streams"] if s["codec_type"] == "video"]
    assert len(videos) == 1 and videos[0]["codec_name"] == "h264"
    assert not videos[0].get("disposition", {}).get("attached_pic")
