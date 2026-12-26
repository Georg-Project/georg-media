# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for exact PCM byte math and pure-Python μ-law conversion."""

import struct

import pytest

from georg.dial_a_sermon.pcm import (
    PCM_BYTES_PER_SECOND,
    PCM_FRAME_BYTES,
    align_frame_offset,
    align_sample_offset,
    frames,
    linear_to_mulaw,
    offset_for_seconds,
    pcm16k_to_mulaw8k,
    seek_offset,
)


def sample16(*values: int) -> bytes:
    return struct.pack(f"<{len(values)}h", *values)


def test_exact_pcm_byte_math() -> None:
    assert PCM_BYTES_PER_SECOND == 32_000
    assert PCM_FRAME_BYTES == 640
    assert offset_for_seconds(1) == 32_000
    assert offset_for_seconds(30) == 960_000
    assert offset_for_seconds(300) == 9_600_000
    assert offset_for_seconds(-1) == 0
    assert align_sample_offset(641) == 640
    assert align_frame_offset(641) == 640
    assert align_frame_offset(639) == 0
    assert seek_offset(1000, -30) == 0
    assert seek_offset(1_000_000, -30) == 40_000
    assert seek_offset(1_000_000, 30) == 1_960_000


def test_frames_are_twenty_milliseconds_and_frame_aligned() -> None:
    pcm = bytes(641 * 3)
    result = list(frames(pcm, start=641))
    assert len(result) == 2
    assert all(len(frame) == 640 for frame in result)
    assert result[0] == pcm[640:1280]


def test_mulaw_known_vectors() -> None:
    assert linear_to_mulaw(0) == 0xFF
    assert linear_to_mulaw(1000) == 0xCE
    assert linear_to_mulaw(-1000) == 0x4E
    assert linear_to_mulaw(32767) == 0x80
    assert linear_to_mulaw(-32768) == 0x00


def test_16k_l16_to_8k_mulaw_frame_conversion() -> None:
    frame = sample16(*([1000, 1000] * 160))
    converted = pcm16k_to_mulaw8k(frame)
    assert len(frame) == 640
    assert len(converted) == 160
    assert converted == bytes([0xCE]) * 160


def test_decimation_averages_each_input_pair() -> None:
    frame = sample16(1000, 3000, -1000, -3000) * 80
    converted = pcm16k_to_mulaw8k(frame)
    assert len(converted) == 160
    assert converted[0] == linear_to_mulaw(2000)
    assert converted[1] == linear_to_mulaw(-2000)
    assert converted[:4] == bytes([linear_to_mulaw(2000), linear_to_mulaw(-2000)] * 2)


def test_pcm_conversion_rejects_incomplete_decimation_pairs() -> None:
    with pytest.raises(ValueError, match="complete sample pairs"):
        pcm16k_to_mulaw8k(b"\0\0\0")
