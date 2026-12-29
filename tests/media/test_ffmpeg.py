# SPDX-License-Identifier: AGPL-3.0-only
import shutil
import subprocess
from pathlib import Path

import pytest

from georg.core.config import default_renditions
from georg.core.types import TimeRange
from georg.media import (
    MediaError,
    artifact_ref,
    cut,
    encode_mp3,
    extract_audio,
    probe,
    transcode_pcm_s16le_16k,
    verify_decode,
)
from georg.media.ffmpeg import packet_audio_duration_ms

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def tone_video(path: Path, seconds: float, freq: int = 440) -> Path:
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={seconds}",
         "-f", "lavfi", "-i", f"color=size=64x64:rate=10:duration={seconds}",
         "-shortest", "-c:v", "libx264", "-c:a", "aac", str(path)],
        check=True,
    )  # fmt: skip
    return path


def test_probe_reports_streams(tmp_path: Path) -> None:
    info = probe(tone_video(tmp_path / "a.mp4", 2))
    assert info.has_audio and info.has_video
    assert abs(info.duration_ms - 2000) < 150


def test_extract_joins_parts_in_order(tmp_path: Path) -> None:
    parts = [tone_video(tmp_path / "1.mp4", 2), tone_video(tmp_path / "2.mp4", 3, 880)]
    out = extract_audio(parts, tmp_path / "service.flac")
    info = probe(out)
    assert not info.has_video
    assert info.sample_rate == 44100 and info.channels == 2
    assert abs(info.duration_ms - 5000) < 200


def test_cut_and_encode_renditions(tmp_path: Path) -> None:
    service = extract_audio([tone_video(tmp_path / "v.mp4", 6)], tmp_path / "s.flac")
    sermon = cut(service, TimeRange(start_ms=1000, end_ms=4000), tmp_path / "c.flac", fade_ms=200)
    assert abs(probe(sermon).duration_ms - 3000) < 100
    for spec in default_renditions():
        mp3 = encode_mp3(sermon, tmp_path / f"{spec.name}.mp3", spec, tags={"title": "Test"})
        ref = artifact_ref(mp3, "audio/mpeg", expected_ms=3000)
        info = probe(mp3)
        assert info.channels == spec.channels and info.sample_rate == spec.sample_rate
        assert len(ref.sha256) == 64 and ref.size > 0
    assert not list(tmp_path.glob(".*partial*"))


def test_verify_rejects_wrong_duration_and_garbage(tmp_path: Path) -> None:
    flac = extract_audio([tone_video(tmp_path / "v.mp4", 2)], tmp_path / "s.flac")
    with pytest.raises(MediaError, match="expected"):
        verify_decode(flac, expected_ms=5000)
    junk = tmp_path / "junk.mp3"
    junk.write_bytes(b"not audio" * 100)
    with pytest.raises(MediaError):
        verify_decode(junk)


def test_packet_audio_duration_ignores_video_only_tail(tmp_path: Path) -> None:
    source = tmp_path / "tail.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=duration=2:size=64x64:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=1",
            "-c:v",
            "libx264",
            "-c:a",
            "alac",
            str(source),
        ],
        check=True,
    )

    assert probe(source).duration_ms == 2000
    assert abs(packet_audio_duration_ms(source) - 1000) < 30


def test_transcode_pcm_s16le_16k_writes_raw_mono_pcm(tmp_path: Path) -> None:
    source = tone_video(tmp_path / "tone.mp4", 1)
    output = transcode_pcm_s16le_16k(source, tmp_path / "tone.pcm")
    size = output.stat().st_size
    assert size % 2 == 0
    assert 30_000 <= size <= 34_000
    assert output.read_bytes() != b"\x00" * size
    assert not list(tmp_path.glob(".*partial*"))
