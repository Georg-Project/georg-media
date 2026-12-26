# SPDX-License-Identifier: AGPL-3.0-only
"""Pure-Python byte math and DSP for 16 kHz PCM telephone streaming."""

import struct
from collections.abc import Iterator

PCM_SAMPLE_RATE = 16_000
PCM_BYTES_PER_SECOND = 32_000
PCM_BYTES_PER_SAMPLE = 2
PCM_FRAME_MS = 20
PCM_FRAME_BYTES = 640
PCM_FETCH_BYTES = 65_280
MULAW_FRAME_BYTES = 160
ULAW_BIAS = 0x84
ULAW_CLIP = 32_635


def offset_for_seconds(seconds: int | float) -> int:
    """Exact PCM byte offset for `seconds`, rounded down to a sample boundary."""
    if seconds < 0:
        return 0
    return int(seconds * PCM_BYTES_PER_SECOND) & ~1


def align_sample_offset(offset: int) -> int:
    """Clamp `offset` nonnegative and align it to a 16-bit sample boundary."""
    return max(0, offset) & ~1


def align_frame_offset(offset: int) -> int:
    """Clamp `offset` nonnegative and align it to one 20 ms PCM frame."""
    return max(0, offset) - (max(0, offset) % PCM_FRAME_BYTES)


def seek_offset(offset: int, seconds_delta: int | float) -> int:
    """Move a PCM byte offset by seconds without crossing zero or sample alignment."""
    return align_sample_offset(offset + int(seconds_delta * PCM_BYTES_PER_SECOND))


def frames(pcm: bytes, start: int = 0) -> Iterator[bytes]:
    """Yield complete 20 ms frames beginning at a sample-aligned byte offset."""
    position = align_frame_offset(start)
    while position + PCM_FRAME_BYTES <= len(pcm):
        yield pcm[position : position + PCM_FRAME_BYTES]
        position += PCM_FRAME_BYTES


def _average_decimate_16k_to_8k(frame: bytes) -> list[int]:
    if len(frame) % 4:
        raise ValueError("16 kHz PCM input length must contain complete sample pairs")
    samples = struct.unpack(f"<{len(frame) // 2}h", frame)
    return [round((samples[index] + samples[index + 1]) / 2) for index in range(0, len(samples), 2)]


def linear_to_mulaw(sample: int) -> int:
    """Encode one signed 16-bit linear sample as ITU-T G.711 μ-law.

    G.711 companding is defined on a 14-bit linear magnitude. The arithmetic
    conversion below intentionally matches the traditional reference implementation,
    including the asymmetry of very small negative and positive amplitudes.
    """
    sample = max(-32768, min(32767, sample)) >> 2
    if sample < 0:
        sample = -sample
        mask = 0x7F
    else:
        mask = 0xFF
    sample = min(sample, ULAW_CLIP >> 2) + (ULAW_BIAS >> 2)
    exponent = 7
    exponent_mask = 0x4000 >> 2
    while exponent > 0 and not sample & exponent_mask:
        exponent -= 1
        exponent_mask >>= 1
    mantissa = (sample >> (exponent + 1)) & 0x0F
    return ((exponent << 4) | mantissa) ^ mask


def pcm16k_to_mulaw8k(frame: bytes) -> bytes:
    """Convert 16 kHz mono s16le PCM to 8 kHz G.711 μ-law by 2:1 averaging."""
    return bytes(linear_to_mulaw(sample) for sample in _average_decimate_16k_to_8k(frame))
