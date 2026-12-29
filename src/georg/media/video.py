# SPDX-License-Identifier: AGPL-3.0-only
"""Video rendition engine: plan and render publish-ready service videos.

Takes the service's source video part(s), a mode, boundaries, optional reading
spans, and optional intro/outro clips, and renders a normalized H.264/AAC MP4
with dip-to-black transitions, per-segment loudness normalization, optional
Scripture badges, and YouTube-style chapter timestamps.

`plan_video_segments` is pure: the renderer probes every input first and passes
the durations in, so the chapter arithmetic can be tested without ffmpeg.
"""

import json
import logging
import re
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import ConfigDict, Field, model_validator

from georg.core.types import MediaInput, Model, RemoteMedia, ServiceBoundaries
from georg.media import ffmpeg, range_proxy
from georg.media.ffmpeg import MediaError, probe

logger = logging.getLogger(__name__)

VideoMode = Literal["sermon_only", "sermon_and_readings"]

MP4_MIME = "video/mp4"

VIDEO_ENGINE_VERSION = "1"
"""Bump whenever the rendered output for the same inputs and profile changes."""


class MissingSourceVideoError(MediaError):
    """A source part selected for video rendering has no video stream."""


class VideoReadingSpan(Model):
    """One reading cut from the source timeline, with optional badge overlay."""

    label: str
    start_ms: int = Field(ge=0)
    end_ms: int
    chapter_title: str | None = None
    overlay_text: str | None = None

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms must be greater than start_ms")
        return self

    @property
    def effective_chapter_title(self) -> str:
        return self.chapter_title or self.label


class VideoEncodingProfile(Model):
    model_config = ConfigDict(frozen=True, extra="forbid")

    width: int = Field(default=1920, gt=0)
    height: int = Field(default=1080, gt=0)
    fps: int = Field(default=30, gt=0)
    video_bitrate_kbps: int = Field(default=3300, gt=0)
    preset: str = "fast"
    audio_bitrate_kbps: int = Field(default=128, gt=0)
    audio_sample_rate: int = Field(default=48000, gt=0)
    target_lufs: float | None = Field(default=-16.0, ge=-70, le=-5)
    transition_fade_ms: int = Field(default=500, ge=0)
    edge_fade_ms: int = Field(default=150, ge=0)
    draw_overlay_badges: bool = True


class VideoClip(Model):
    """An intro or outro file with its probed duration."""

    path: Path
    duration_ms: int = Field(gt=0)


class VideoPiece(Model):
    """A cut of one input file, in file-local milliseconds."""

    path: Path
    part_index: int | None = None
    """Index into the source-part sequence; None for intro/outro clips."""
    start_ms: int = Field(ge=0)
    end_ms: int

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms must be greater than start_ms")
        return self

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


SegmentKind = Literal["intro", "reading", "sermon", "outro"]


class PlannedVideoSegment(Model):
    kind: SegmentKind
    pieces: tuple[VideoPiece, ...]
    chapter_title: str
    reading: VideoReadingSpan | None = None

    @property
    def duration_ms(self) -> int:
        return sum(piece.duration_ms for piece in self.pieces)


class VideoChapter(Model):
    start_ms: int = Field(ge=0)
    title: str


class VideoRenderPlan(Model):
    segments: tuple[PlannedVideoSegment, ...]
    chapters: tuple[VideoChapter, ...]

    @property
    def total_duration_ms(self) -> int:
        return sum(seg.duration_ms for seg in self.segments)


def format_youtube_chapters(chapters: Sequence[VideoChapter]) -> str:
    """Format chapters as YouTube description lines (`M:SS` or `H:MM:SS`)."""
    lines = []
    for chapter in chapters:
        total = chapter.start_ms // 1000
        minutes, seconds = divmod(total, 60)
        hours, minutes = divmod(minutes, 60)
        stamp = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"
        lines.append(f"{stamp} {chapter.title}")
    return "\n".join(lines)


def _frame_aligned_chapters(
    plan: VideoRenderPlan, profile: VideoEncodingProfile
) -> tuple[VideoChapter, ...]:
    """Chapter positions snapped to whole output frames.

    ffmpeg quantizes each segment to whole frames at the output fps, so planned
    millisecond positions drift by up to a frame per segment. Rounding each
    segment's duration to frame granularity before accumulating keeps chapters
    within sub-frame accuracy of the real concatenated timeline.
    """
    chapters: list[VideoChapter] = []
    position_ms = 0
    for segment in plan.segments:
        chapters.append(VideoChapter(start_ms=position_ms, title=segment.chapter_title))
        frames = round(segment.duration_ms * profile.fps / 1000)
        position_ms += round(frames * 1000 / profile.fps)
    return tuple(chapters)


def _total_duration(part_durations_ms: Sequence[int]) -> int:
    return sum(part_durations_ms)


def _split_source_range(
    parts: Sequence[MediaInput],
    part_durations_ms: Sequence[int],
    start_ms: int,
    end_ms: int,
) -> tuple[VideoPiece, ...]:
    """Split a source-timeline range into per-part pieces."""
    total = _total_duration(part_durations_ms)
    if end_ms > total:
        raise ValueError(f"range end {end_ms} ms exceeds source duration {total} ms")
    pieces: list[VideoPiece] = []
    offset = 0
    for index, (part, duration) in enumerate(zip(parts, part_durations_ms, strict=True)):
        path = part if isinstance(part, Path) else Path(part.name)
        part_start, part_end = offset, offset + duration
        offset = part_end
        if end_ms <= part_start or start_ms >= part_end:
            continue
        pieces.append(
            VideoPiece(
                path=path,
                start_ms=max(start_ms, part_start) - part_start,
                end_ms=min(end_ms, part_end) - part_start,
                part_index=index,
            )
        )
    if not pieces:
        raise ValueError(f"range {start_ms}..{end_ms} ms covers no source media")
    return tuple(pieces)


def plan_video_segments(
    mode: VideoMode,
    boundaries: ServiceBoundaries,
    *,
    parts: Sequence[MediaInput],
    part_durations_ms: Sequence[int],
    readings: Sequence[VideoReadingSpan] = (),
    intro: VideoClip | None = None,
    outro: VideoClip | None = None,
) -> VideoRenderPlan:
    """Resolve `mode` into ordered segments and exact output-timeline chapters.

    Pure: all input durations are passed in. `sermon_and_readings` requires at
    least one reading; readings are sorted chronologically regardless of the
    order given.
    """
    if mode not in ("sermon_only", "sermon_and_readings"):
        raise ValueError(f"unsupported video mode: {mode!r}")
    if len(parts) != len(part_durations_ms):
        raise ValueError("parts and part_durations_ms must have the same length")
    if not parts:
        raise ValueError("no source parts")
    if mode == "sermon_and_readings" and not readings:
        raise ValueError("sermon_and_readings requires at least one reading")

    segments: list[PlannedVideoSegment] = []
    if intro is not None:
        segments.append(
            PlannedVideoSegment(
                kind="intro",
                pieces=(VideoPiece(path=intro.path, start_ms=0, end_ms=intro.duration_ms),),
                chapter_title="Intro",
            )
        )
    if mode == "sermon_and_readings":
        for reading in sorted(readings, key=lambda r: r.start_ms):
            segments.append(
                PlannedVideoSegment(
                    kind="reading",
                    pieces=_split_source_range(
                        parts, part_durations_ms, reading.start_ms, reading.end_ms
                    ),
                    chapter_title=reading.effective_chapter_title,
                    reading=reading,
                )
            )
    segments.append(
        PlannedVideoSegment(
            kind="sermon",
            pieces=_split_source_range(
                parts, part_durations_ms, boundaries.sermon_start_ms, boundaries.sermon_end_ms
            ),
            chapter_title="Sermon",
        )
    )
    if outro is not None:
        segments.append(
            PlannedVideoSegment(
                kind="outro",
                pieces=(VideoPiece(path=outro.path, start_ms=0, end_ms=outro.duration_ms),),
                chapter_title="Outro",
            )
        )

    chapters: list[VideoChapter] = []
    position = 0
    for segment in segments:
        chapters.append(VideoChapter(start_ms=position, title=segment.chapter_title))
        position += segment.duration_ms
    return VideoRenderPlan(segments=tuple(segments), chapters=tuple(chapters))


@lru_cache(maxsize=1)
def _drawtext_available() -> bool:
    try:
        proc = subprocess.run(
            [ffmpeg.FFMPEG, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return False
    return bool(re.search(r"\bdrawtext\b", proc.stdout))


@lru_cache(maxsize=1)
def _serif_font() -> str | None:
    try:
        proc = subprocess.run(
            ["fc-match", "--format=%{file}", "serif"],
            capture_output=True,
            text=True,
            check=False,
        )
        candidate = proc.stdout.strip()
        if proc.returncode == 0 and candidate and Path(candidate).is_file():
            return candidate
    except FileNotFoundError:
        pass
    for fallback in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
        "/usr/share/fonts/liberation-serif/LiberationSerif-Regular.ttf",
    ):
        if Path(fallback).is_file():
            return fallback
    return None


def _escape_badge_text(text: str) -> str:
    """Escape badge text for drawtext expansion when read from a textfile.

    Reading the text from a file removes every filtergraph-layer escaping concern
    (apostrophes, colons, commas); only drawtext's own `%` expansion and the
    backslash that escapes it need attention.
    """
    return text.replace("\\", "\\\\").replace("%", "\\%")


def _escape_filtergraph_path(path: str) -> str:
    return path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _sec(ms: int) -> str:
    return f"{ms / 1000:.3f}"


class _SegmentRender:
    def __init__(self, segment: PlannedVideoSegment, index: int) -> None:
        self.segment = segment
        self.index = index
        self.piece_has_audio: list[bool] = []
        self.input_count = 0
        self.loudness_apply: str | None = None
        self.silent = False


def _piece_input_args(
    piece: VideoPiece,
    parts: Sequence[MediaInput],
    remote_urls: Mapping[int, str],
) -> list[str]:
    """ffmpeg input arguments for one cut, streaming remote source parts if needed."""
    source: MediaInput = piece.path
    if piece.part_index is not None:
        source = parts[piece.part_index]
    url = remote_urls.get(id(source)) if isinstance(source, RemoteMedia) else None
    return [
        "-ss",
        _sec(piece.start_ms),
        "-t",
        _sec(piece.duration_ms),
        *ffmpeg._input_args(source, url=url),
    ]


def _measure_segment_loudness(
    segment: PlannedVideoSegment,
    piece_has_audio: Sequence[bool],
    *,
    target_lufs: float,
    sample_rate: int,
    parts: Sequence[MediaInput],
    remote_urls: Mapping[int, str],
) -> str | None:
    """First loudnorm pass over a segment's joined audio; None when silent/unusable."""
    inputs: list[str] = []
    chains = []
    labels: list[str] = []
    input_index = 0
    for piece, has_audio in zip(segment.pieces, piece_has_audio, strict=True):
        if not has_audio:
            continue
        inputs += _piece_input_args(piece, parts, remote_urls)
        label = f"m{len(labels)}"
        chains.append(
            f"[{input_index}:a]"
            f"aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo[{label}]"
        )
        labels.append(f"[{label}]")
        input_index += 1
    if not labels:
        return None
    if len(labels) == 1:
        joined = labels[0].strip("[]")
        graph = ";".join(
            [*chains, f"[{joined}]loudnorm=I={target_lufs:g}:TP=-1.5:LRA=11:print_format=json[nul]"]
        )
    else:
        graph = ";".join(
            [
                *chains,
                f"{''.join(labels)}concat=n={len(labels)}:v=0:a=1[cat]",
                "[cat]loudnorm=" + _loudnorm_apply_args(target_lufs) + ":print_format=json[nul]",
            ]
        )
    cmd = [
        ffmpeg.FFMPEG,
        "-hide_banner",
        "-nostdin",
        "-nostats",
        "-loglevel",
        "info",
        *inputs,
        "-filter_complex",
        graph,
        "-map",
        "[nul]",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    stats = _parse_loudnorm_json(proc.stderr)
    if stats is None:
        return None
    integrated, true_peak, loudness_range, threshold, offset = stats
    apply = (
        f"loudnorm=I={target_lufs:g}:TP=-1.5:LRA=11"
        f":measured_I={integrated:.2f}:measured_TP={true_peak:.2f}"
        f":measured_LRA={loudness_range:.2f}:measured_thresh={threshold:.2f}"
        f":offset={offset:.2f}:linear=true"
    )
    return apply


def _loudnorm_apply_args(target_lufs: float) -> str:
    return f"I={target_lufs:g}:TP=-1.5:LRA=11"


def _parse_loudnorm_json(stderr: str) -> tuple[float, float, float, float, float] | None:
    start, end = stderr.rfind("{"), stderr.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        raw = json.loads(stderr[start : end + 1])
        values = (
            float(raw["input_i"]),
            float(raw["input_tp"]),
            float(raw["input_lra"]),
            float(raw["input_thresh"]),
            float(raw["target_offset"]),
        )
    except (ValueError, KeyError):
        return None
    if any(v != v or v in (float("inf"), float("-inf")) for v in values[:4]):
        return None
    return values


def _fade_times(
    duration_ms: int,
    fade_ms: int,
) -> tuple[float, float] | None:
    """(start_seconds, duration_seconds) of a fade-out, clamped to half the segment."""
    if fade_ms <= 0:
        return None
    fade = min(fade_ms, max(duration_ms // 2, 1)) / 1000
    return (max(duration_ms / 1000 - fade, 0.0), fade)


def _build_graph(
    plan: VideoRenderPlan,
    profile: VideoEncodingProfile,
    renders: Sequence[_SegmentRender],
    badge_files: Mapping[int, Path],
    parts: Sequence[MediaInput],
    remote_urls: Mapping[int, str],
) -> tuple[str, list[str]]:
    """Build the filter_complex graph and the input argument list for the render."""
    inputs: list[str] = []
    chains: list[str] = []
    input_index = 0
    font = _serif_font() if profile.draw_overlay_badges else None
    badge_ok = profile.draw_overlay_badges and _drawtext_available() and font is not None
    if profile.draw_overlay_badges and not badge_ok:
        logger.warning("drawtext filter or serif font unavailable; Scripture badges disabled")

    last = len(plan.segments) - 1
    for render in renders:
        seg = render.segment
        n = render.index
        piece_labels: list[str] = []
        for piece in seg.pieces:
            inputs += _piece_input_args(piece, parts, remote_urls)
            v_label = f"pv{n}_{len(piece_labels)}"
            a_label = f"pa{n}_{len(piece_labels)}"
            chains.append(
                f"[{input_index}:v]"
                f"scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1,"
                f"scale={profile.width}:{profile.height}:force_original_aspect_ratio=decrease,"
                f"pad={profile.width}:{profile.height}:(ow-iw)/2:(oh-ih)/2,"
                f"setsar=1,fps={profile.fps},format=yuv420p[{v_label}]"
            )
            has_audio = render.piece_has_audio[len(piece_labels)]
            if has_audio:
                chains.append(
                    f"[{input_index}:a]"
                    f"aresample={profile.audio_sample_rate},"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo[{a_label}]"
                )
            else:
                chains.append(
                    f"anullsrc=channel_layout=stereo:sample_rate={profile.audio_sample_rate},"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"atrim=end={_sec(piece.duration_ms)},asetpts=PTS-STARTPTS[{a_label}]"
                )
            piece_labels.append(f"[{v_label}][{a_label}]")
            input_index += 1

        if len(piece_labels) == 1:
            v_cat, a_cat = piece_labels[0].split("][")
            v_cat = v_cat.strip("[]")
            a_cat = a_cat.strip("[]")
            chains.append(f"[{v_cat}]copy[vs{n}]")
            chains.append(f"[{a_cat}]acopy[as{n}]")
        else:
            count = len(piece_labels)
            chains.append(f"{''.join(piece_labels)}concat=n={count}:v=1:a=1[vs{n}][as{n}]")

        v_filters: list[str] = []
        a_filters: list[str] = []
        if render.loudness_apply is not None:
            a_filters.append(render.loudness_apply)

        fade_in_ms = profile.edge_fade_ms if n == 0 else profile.transition_fade_ms
        fade_out_ms = profile.edge_fade_ms if n == last else profile.transition_fade_ms

        if fade_in_ms:
            fade = min(fade_in_ms, max(seg.duration_ms // 2, 1)) / 1000
            v_filters.append(f"fade=t=in:st=0:d={fade:.3f}")
            a_filters.append(f"afade=t=in:st=0:d={fade:.3f}")
        out = _fade_times(seg.duration_ms, fade_out_ms)
        if out is not None:
            v_filters.append(f"fade=t=out:st={out[0]:.3f}:d={out[1]:.3f}")
            a_filters.append(f"afade=t=out:st={out[0]:.3f}:d={out[1]:.3f}")

        if badge_ok and seg.reading is not None and seg.reading.overlay_text and font is not None:
            textfile = badge_files.get(n)
            if textfile is not None:
                fontfile = _escape_filtergraph_path(font)
                size = max(profile.height // 24, 12)
                escaped = _escape_filtergraph_path(str(textfile))
                v_filters.append(
                    f"drawtext=fontfile='{fontfile}':textfile='{escaped}':fontsize={size}"
                    f":fontcolor=white:x=16:y=16:box=1:boxcolor=black@0.65:boxborderw=10"
                )

        v_chain = ",".join(v_filters) if v_filters else "copy"
        a_chain = ",".join(a_filters) if a_filters else "acopy"
        chains.append(f"[vs{n}]{v_chain}[vo{n}]")
        chains.append(f"[as{n}]{a_chain}[ao{n}]")

    joined = "".join(f"[vo{n}][ao{n}]" for n in range(len(plan.segments)))
    chains.append(f"{joined}concat=n={len(plan.segments)}:v=1:a=1[vout][aout]")
    return ";".join(chains), inputs


def _probe_video_stream(path: Path) -> tuple[int, int, int]:
    out = ffmpeg._run(
        [
            ffmpeg.FFPROBE,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,avg_frame_rate",
            "-print_format",
            "json",
            str(path),
        ]
    )
    data = json.loads(out)
    streams = data.get("streams") or []
    if not streams:
        raise MediaError(f"{path}: no video stream")
    stream = streams[0]
    num, _, den = str(stream.get("avg_frame_rate", "0/1")).partition("/")
    try:
        fps = round(int(num) / max(int(den), 1))
    except ValueError:
        fps = 0
    return int(stream["width"]), int(stream["height"]), fps


def _render_once(
    inputs: Sequence[str], graph: str, profile: VideoEncodingProfile, dest: Path
) -> None:
    ffmpeg._ffmpeg(
        *inputs,
        "-filter_complex",
        graph,
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        profile.preset,
        "-b:v",
        f"{profile.video_bitrate_kbps}k",
        "-maxrate",
        f"{profile.video_bitrate_kbps}k",
        "-bufsize",
        f"{profile.video_bitrate_kbps * 2}k",
        "-pix_fmt",
        "yuv420p",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-c:a",
        "aac",
        "-b:a",
        f"{profile.audio_bitrate_kbps}k",
        "-ar",
        str(profile.audio_sample_rate),
        "-movflags",
        "+faststart",
        str(dest),
    )


class VideoRenderResult(Model):
    output_path: Path
    duration_ms: int
    size_bytes: int
    chapters: tuple[VideoChapter, ...]
    width: int
    height: int
    fps: int


def timeline_part_durations_ms(
    parts: Sequence[MediaInput], part_infos: Sequence[ffmpeg.MediaInfo]
) -> list[int]:
    """Source-part durations on the decoded-audio concatenation timeline."""
    if len(parts) != len(part_infos):
        raise ValueError("parts and part_infos must have the same length")
    return [
        ffmpeg.packet_audio_duration_media(part)
        if len(parts) > 1 and info.has_audio
        else info.duration_ms
        for part, info in zip(parts, part_infos, strict=True)
    ]


def render_video(
    parts: Sequence[MediaInput],
    mode: VideoMode,
    boundaries: ServiceBoundaries,
    output_path: Path,
    *,
    readings: Sequence[VideoReadingSpan] = (),
    intro: Path | None = None,
    outro: Path | None = None,
    profile: VideoEncodingProfile | None = None,
) -> VideoRenderResult:
    """Render the planned video to a publish-ready H.264/AAC MP4 at `output_path`."""
    profile = profile or VideoEncodingProfile()
    if not parts:
        raise MediaError("no source parts")
    part_infos = [
        ffmpeg.probe_media(part, retryable=isinstance(part, RemoteMedia)) for part in parts
    ]
    if not any(info.has_video for info in part_infos):
        raise MissingSourceVideoError("source parts have no video stream")
    # Review/audio timelines concatenate decoded audio. Compressed-audio packet
    # durations track that decoded length more closely than container metadata:
    # AAC streams commonly decode slightly beyond their advertised duration,
    # while a video stream can also continue after the audio has ended.
    part_durations = timeline_part_durations_ms(parts, part_infos)
    part_audio = [info.has_audio for info in part_infos]

    intro_clip = None
    intro_audio = True
    if intro is not None:
        info = probe(intro)
        if not info.has_video:
            raise MediaError(f"{intro}: no video stream")
        intro_clip = VideoClip(path=intro, duration_ms=info.duration_ms)
        intro_audio = info.has_audio
    outro_clip = None
    outro_audio = True
    if outro is not None:
        info = probe(outro)
        if not info.has_video:
            raise MediaError(f"{outro}: no video stream")
        outro_clip = VideoClip(path=outro, duration_ms=info.duration_ms)
        outro_audio = info.has_audio

    plan = plan_video_segments(
        mode,
        boundaries,
        parts=parts,
        part_durations_ms=part_durations,
        readings=readings,
        intro=intro_clip,
        outro=outro_clip,
    )
    for segment in plan.segments:
        for piece in segment.pieces:
            if piece.part_index is None:
                continue
            info = part_infos[piece.part_index]
            part = parts[piece.part_index]
            name = part.name if isinstance(part, RemoteMedia) else str(part)
            if not info.has_video:
                raise MissingSourceVideoError(f"{name}: no video stream in selected source range")
            if info.has_audio and abs(info.audio_start_ms - info.video_start_ms) > round(
                1000 / profile.fps
            ):
                raise ffmpeg.AudioTimelineDurationUnknownError(
                    f"{name}: audio and video stream start times do not align"
                )

    with range_proxy.serve_all(list(parts)) as remote_urls:
        renders: list[_SegmentRender] = []
        for index, segment in enumerate(plan.segments):
            render = _SegmentRender(segment, index)
            for piece in segment.pieces:
                if segment.kind == "intro":
                    render.piece_has_audio.append(intro_audio)
                elif segment.kind == "outro":
                    render.piece_has_audio.append(outro_audio)
                elif piece.part_index is not None:
                    render.piece_has_audio.append(part_audio[piece.part_index])
                else:
                    render.piece_has_audio.append(True)
            if profile.target_lufs is not None:
                render.loudness_apply = _measure_segment_loudness(
                    segment,
                    render.piece_has_audio,
                    target_lufs=profile.target_lufs,
                    sample_rate=profile.audio_sample_rate,
                    parts=parts,
                    remote_urls=remote_urls,
                )
            renders.append(render)

        tmp = ffmpeg._tmp(output_path)
        with tempfile.TemporaryDirectory(prefix="georg-badges-") as badge_dir:
            badge_files: dict[int, Path] = {}
            for render in renders:
                if render.segment.reading is not None and render.segment.reading.overlay_text:
                    badge_path = Path(badge_dir) / f"badge{render.index}.txt"
                    # drawtext parses the textfile path a second time after the
                    # filtergraph layer, and no quoting survives both for an
                    # apostrophe — skip the badge rather than abort the render.
                    if not re.fullmatch(r"[\w\-./]+", str(badge_path)):
                        logger.warning(
                            "badge path %s unsafe for drawtext; badge skipped", badge_path
                        )
                        continue
                    badge_path.write_text(
                        _escape_badge_text(render.segment.reading.overlay_text), encoding="utf-8"
                    )
                    badge_files[render.index] = badge_path
            graph, inputs = _build_graph(plan, profile, renders, badge_files, parts, remote_urls)
            _render_once(inputs, graph, profile, tmp)
    tmp.replace(output_path)

    info = probe(output_path)
    width, height, fps = _probe_video_stream(output_path)
    return VideoRenderResult(
        output_path=output_path,
        duration_ms=info.duration_ms,
        size_bytes=output_path.stat().st_size,
        chapters=_frame_aligned_chapters(plan, profile),
        width=width,
        height=height,
        fps=fps,
    )


# --- service-span archive trim (ADR 0011 section 2) -------------------------


class ServiceArchiveProfile(Model):
    """Typed annual-archive encoding preset (ADR 0011 section 2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    width: int = Field(gt=0)
    height: int = Field(gt=0)
    fps: int = Field(default=30, gt=0)
    video_bitrate_kbps: int = Field(gt=0)
    maxrate_kbps: int = Field(gt=0)
    bufsize_kbps: int = Field(gt=0)
    audio_bitrate_kbps: int = Field(default=128, gt=0)
    audio_sample_rate: int = Field(default=48000, gt=0)
    preset: str = "fast"

    @property
    def bitrate_ceiling_kbps(self) -> int:
        return self.video_bitrate_kbps + self.audio_bitrate_kbps


SERVICE_ARCHIVE_PROFILES: dict[str, ServiceArchiveProfile] = {
    "compact": ServiceArchiveProfile(
        width=1280, height=720, video_bitrate_kbps=1000, maxrate_kbps=1200, bufsize_kbps=2400
    ),
    "default": ServiceArchiveProfile(
        width=1920, height=1080, video_bitrate_kbps=2100, maxrate_kbps=2500, bufsize_kbps=5000
    ),
    "high": ServiceArchiveProfile(
        width=1920, height=1080, video_bitrate_kbps=3300, maxrate_kbps=4000, bufsize_kbps=8000
    ),
}

LOSSLESS_MAX_BITRATE_KBPS = 6700
"""Absolute pass-through ceiling: 3.0 GB/hr (ADR 0011 section 2)."""

LOSSLESS_BITRATE_TOLERANCE = 0.10
"""How far the source total bitrate may exceed the profile ceiling and still copy."""

_MP4_FORMATS = {"mov", "mp4", "m4v"}


class ServiceTrimResult(Model):
    output_path: Path
    duration_ms: int
    size_bytes: int
    used_stream_copy: bool
    profile: str


def _probe_streams_full(target: str) -> dict[str, Any]:
    out = ffmpeg._run(
        [
            ffmpeg.FFPROBE,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            target,
        ]
    )
    result: dict[str, Any] = json.loads(out)
    return result


def _stream_copy_eligible(data: dict[str, Any], profile: ServiceArchiveProfile) -> bool:
    """Whether the single covering source qualifies for lossless `-c copy` trim."""
    format_names = set(str(data.get("format", {}).get("format_name", "")).split(","))
    if not format_names & _MP4_FORMATS:
        return False
    streams = data.get("streams", [])
    videos = [s for s in streams if s.get("codec_type") == "video"]
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    # `-map 0:v:0` selects the first video stream absolutely, so anything beyond
    # a single recording stream (cover art, a second angle) breaks the mapping
    # between what is probed here and what ffmpeg copies — re-encode instead.
    if len(videos) != 1 or audio is None:
        return False
    video = videos[0]
    if video.get("disposition", {}).get("attached_pic"):
        return False
    if video.get("codec_name") != "h264" or video.get("pix_fmt") != "yuv420p":
        return False
    if audio.get("codec_name") != "aac":
        return False
    if int(video.get("width", 0)) > profile.width or int(video.get("height", 0)) > profile.height:
        return False
    bit_rate = data.get("format", {}).get("bit_rate")
    if bit_rate is None:
        return False
    total_kbps = float(bit_rate) / 1000
    ceiling = profile.bitrate_ceiling_kbps * (1 + LOSSLESS_BITRATE_TOLERANCE)
    return total_kbps <= ceiling and total_kbps <= LOSSLESS_MAX_BITRATE_KBPS


def _trim_copy(piece: VideoPiece, part: MediaInput, url: str | None, dest: Path) -> None:
    input_args = ffmpeg._input_args(part, url=url)
    ffmpeg._ffmpeg(
        "-ss",
        _sec(piece.start_ms),
        "-t",
        _sec(piece.duration_ms),
        *input_args,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(dest),
    )


def _trim_reencode(
    pieces: Sequence[VideoPiece],
    piece_has_audio: Sequence[bool],
    parts: Sequence[MediaInput],
    remote_urls: Mapping[int, str],
    profile: ServiceArchiveProfile,
    dest: Path,
) -> None:
    inputs: list[str] = []
    for piece in pieces:
        inputs += _piece_input_args(piece, parts, remote_urls)
    chains: list[str] = []
    labels: list[str] = []
    for index, (piece, has_audio) in enumerate(zip(pieces, piece_has_audio, strict=True)):
        v_label = f"tv{index}"
        a_label = f"ta{index}"
        chains.append(
            f"[{index}:v]"
            f"scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1,"
            f"scale={profile.width}:{profile.height}:force_original_aspect_ratio=decrease,"
            f"pad={profile.width}:{profile.height}:(ow-iw)/2:(oh-ih)/2,"
            f"setsar=1,fps={profile.fps},format=yuv420p[{v_label}]"
        )
        if has_audio:
            chains.append(
                f"[{index}:a]"
                f"aresample={profile.audio_sample_rate},"
                f"aformat=sample_fmts=fltp:channel_layouts=stereo[{a_label}]"
            )
        else:
            chains.append(
                f"anullsrc=channel_layout=stereo:sample_rate={profile.audio_sample_rate},"
                f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"atrim=end={_sec(piece.duration_ms)},asetpts=PTS-STARTPTS[{a_label}]"
            )
        labels.append(f"[{v_label}][{a_label}]")
    joined = "".join(labels)
    chains.append(f"{joined}concat=n={len(labels)}:v=1:a=1[vout][aout]")
    ffmpeg._ffmpeg(
        *inputs,
        "-filter_complex",
        ";".join(chains),
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        profile.preset,
        "-b:v",
        f"{profile.video_bitrate_kbps}k",
        "-maxrate",
        f"{profile.maxrate_kbps}k",
        "-bufsize",
        f"{profile.bufsize_kbps}k",
        "-pix_fmt",
        "yuv420p",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-c:a",
        "aac",
        "-b:a",
        f"{profile.audio_bitrate_kbps}k",
        "-ar",
        str(profile.audio_sample_rate),
        "-movflags",
        "+faststart",
        str(dest),
    )


def trim_service_video(
    parts: Sequence[MediaInput],
    service_start_ms: int,
    service_end_ms: int,
    output_path: Path,
    *,
    profile: str = "default",
) -> ServiceTrimResult:
    """Trim the recording to `service_start_ms .. service_end_ms` (ADR 0011 section 2).

    Pass-through inputs (MP4/MOV H.264 yuv420p + AAC, within the profile's
    resolution and bitrate ceiling, and covered by one contiguous source file)
    are trimmed losslessly with `-c copy`, snapping the start to the keyframe at
    or before `service_start_ms` so speech is never clipped. Everything else —
    oversized, high-bitrate, non-H.264/AAC, or multi-part spans crossing part
    boundaries — is re-encoded to the profile's resolution, frame rate, and
    bitrate ceiling.
    """
    if profile not in SERVICE_ARCHIVE_PROFILES:
        raise ValueError(f"unknown service archive profile: {profile!r}")
    preset = SERVICE_ARCHIVE_PROFILES[profile]
    if service_end_ms <= service_start_ms:
        raise ValueError(
            f"service_end_ms ({service_end_ms}) must be greater than service_start_ms"
            f" ({service_start_ms})"
        )
    if not parts:
        raise ValueError("no source parts")

    part_infos = [
        ffmpeg.probe_media(part, retryable=isinstance(part, RemoteMedia)) for part in parts
    ]
    if not any(info.has_video for info in part_infos):
        raise ValueError("source parts have no video stream")
    part_durations = [
        ffmpeg.packet_audio_duration_media(part)
        if len(parts) > 1 and info.has_audio
        else info.duration_ms
        for part, info in zip(parts, part_infos, strict=True)
    ]
    pieces = _split_source_range(parts, part_durations, service_start_ms, service_end_ms)

    tmp = ffmpeg._tmp(output_path)
    used_copy = False
    with range_proxy.serve_all(list(parts)) as remote_urls:
        if len(pieces) == 1:
            piece = pieces[0]
            part: MediaInput = (
                parts[piece.part_index] if piece.part_index is not None else piece.path
            )
            url = remote_urls.get(id(part)) if isinstance(part, RemoteMedia) else None
            target = url or (part.url if isinstance(part, RemoteMedia) else str(part))
            data = _probe_streams_full(target)
            if _stream_copy_eligible(data, preset):
                _trim_copy(piece, part, url, tmp)
                used_copy = True
        if not used_copy:
            piece_has_audio = [
                part_infos[piece.part_index].has_audio if piece.part_index is not None else True
                for piece in pieces
            ]
            _trim_reencode(pieces, piece_has_audio, parts, remote_urls, preset, tmp)
    tmp.replace(output_path)

    info = probe(output_path)
    return ServiceTrimResult(
        output_path=output_path,
        duration_ms=info.duration_ms,
        size_bytes=output_path.stat().st_size,
        used_stream_copy=used_copy,
        profile=profile,
    )
