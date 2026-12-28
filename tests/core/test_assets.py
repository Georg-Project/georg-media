# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for validated public branding asset handling (ADR 0006 §7)."""

import struct
import zlib
from pathlib import Path

import pytest

from georg.core.assets import (
    MAX_FAVICON_BYTES,
    MAX_FONT_BYTES,
    MAX_LOGO_BYTES,
    MAX_VIDEO_ASSET_BYTES,
    AssetError,
    parse_asset_ref,
    resolve_asset_ref,
    resolve_output_asset_options,
    store_asset,
    validate_favicon,
    validate_font,
    validate_logo,
    validate_video,
)
from georg.core.errors import ConfigError


def _png(width: int = 4, height: int = 4, *, corrupt_crc: bool = False) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        if corrupt_crc and kind == b"IDAT":
            crc ^= 0xFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\x00\xff" * width for _ in range(height))
    idat = zlib.compress(raw)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _webp(width: int = 4, height: int = 4) -> bytes:
    # A VP8X container plus a minimal VP8L bitstream chunk.
    vp8x = bytes(10)
    vp8x = vp8x[:4] + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    chunk = b"VP8X" + struct.pack("<I", len(vp8x)) + vp8x
    bitstream = b"VP8L" + struct.pack("<I", 5) + b"\x00" * 5
    body = b"WEBP" + chunk + bitstream
    if len(bitstream) % 2:
        body += b"\x00"
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _ico() -> bytes:
    png = _png(16, 16)
    header = b"\x00\x00\x01\x00" + struct.pack("<H", 1)
    entry = bytes([16, 16, 0, 0]) + struct.pack("<HHII", 1, 32, len(png), 6 + 16)
    return header + entry + png


def test_validate_font_woff2() -> None:
    woff2 = b"wOF2" + b"\x00" * 44
    assert validate_font(woff2) == "woff2"
    with pytest.raises(AssetError, match="WOFF2"):
        validate_font(b"OTTO" + b"\x00" * 44)
    with pytest.raises(AssetError, match="truncated"):
        validate_font(b"wOF2")
    with pytest.raises(AssetError, match="512 KiB"):
        validate_font(b"wOF2" + b"\x00" * MAX_FONT_BYTES)


def test_store_font_asset_content_addressed(tmp_path: Path) -> None:
    data = b"wOF2" + b"\x00" * 44
    ref = store_asset(tmp_path, data, "woff2")
    digest, ext = parse_asset_ref(ref)
    assert ext == "woff2"
    assert (tmp_path / "output-assets" / f"{digest}.woff2").read_bytes() == data


def test_validate_logo_png() -> None:
    assert validate_logo(_png()) == "png"


def test_validate_logo_webp() -> None:
    assert validate_logo(_webp()) == "webp"


def test_validate_favicon_png_and_ico() -> None:
    assert validate_favicon(_png(16, 16)) == "png"
    assert validate_favicon(_png(686, 686)) == "png"
    assert validate_favicon(_png(1024, 1024)) == "png"
    assert validate_favicon(_ico()) == "ico"


def test_svg_rejected() -> None:
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    with pytest.raises(AssetError, match="PNG or WebP"):
        validate_logo(svg)
    with pytest.raises(AssetError, match="PNG or ICO"):
        validate_favicon(svg)


def test_malformed_png_rejected() -> None:
    with pytest.raises(AssetError):
        validate_logo(_png(corrupt_crc=True))
    with pytest.raises(AssetError):
        validate_logo(b"\x89PNG\r\n\x1a\n" + b"\x00" * 10)
    with pytest.raises(AssetError):
        validate_logo(_png() + b"trailing-junk")


def test_polyglot_rejected() -> None:
    polyglot = b"GIF89a" + _png()[8:]
    with pytest.raises(AssetError):
        validate_logo(polyglot)


def test_size_limits() -> None:
    with pytest.raises(AssetError, match="256 KiB"):
        validate_logo(b"\x89PNG\r\n\x1a\n" + b"\x00" * MAX_LOGO_BYTES)
    with pytest.raises(AssetError, match="64 KiB"):
        validate_favicon(b"\x89PNG\r\n\x1a\n" + b"\x00" * MAX_FAVICON_BYTES)


def test_dimension_limits() -> None:
    with pytest.raises(AssetError, match="pixels"):
        validate_logo(_png(4096, 4))
    with pytest.raises(AssetError, match="pixels"):
        validate_favicon(_png(1025, 1025))


def test_store_asset_content_addressed(tmp_path: Path) -> None:
    data = _png()
    ref = store_asset(tmp_path, data, "png")
    digest, ext = parse_asset_ref(ref)
    assert ext == "png"
    stored = tmp_path / "output-assets" / f"{digest}.png"
    assert stored.read_bytes() == data
    assert store_asset(tmp_path, data, "png") == ref  # idempotent


def test_parse_asset_ref_strict() -> None:
    for bad in (
        "",
        "asset:xyz:png",
        "asset:" + "0" * 64 + ":svg",
        "/etc/passwd",
        "asset:" + "0" * 64 + ":png:extra",
        "asset:../xx:png",
    ):
        with pytest.raises(ConfigError):
            parse_asset_ref(bad)


def test_resolve_asset_ref_confined(tmp_path: Path) -> None:
    digest = "a" * 64
    path = resolve_asset_ref(tmp_path, f"asset:{digest}:png")
    assert path == tmp_path / "output-assets" / f"{digest}.png"
    assert path.is_relative_to(tmp_path / "output-assets")


def test_resolve_output_asset_options(tmp_path: Path) -> None:
    data = _png()
    ref = store_asset(tmp_path, data, "png")
    resolved = resolve_output_asset_options({"logo_asset": ref, "bucket": "b"}, tmp_path)
    assert "logo_asset" not in resolved
    logo_path = Path(str(resolved["logo_path"]))
    assert logo_path.read_bytes() == data
    assert resolved["bucket"] == "b"


def test_resolve_output_asset_options_rejects_paths(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not a filesystem path"):
        resolve_output_asset_options({"logo_asset": "/etc/passwd"}, tmp_path)
    with pytest.raises(ConfigError, match="not a filesystem path"):
        resolve_output_asset_options({"logo_asset": "../../secret.png"}, tmp_path)


def test_resolve_output_asset_options_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="missing"):
        resolve_output_asset_options({"logo_asset": "asset:" + "b" * 64 + ":png"}, tmp_path)


def test_resolve_output_asset_options_empty_is_dropped(tmp_path: Path) -> None:
    resolved = resolve_output_asset_options({"logo_asset": None, "x": 1}, tmp_path)
    assert "logo_path" not in resolved and "logo_asset" not in resolved


def test_png_without_image_data_rejected() -> None:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)
    hollow = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")
    with pytest.raises(AssetError, match="no image data"):
        validate_logo(hollow)


def test_ico_with_non_image_entry_rejected() -> None:
    junk = b"not an image at all....."
    header = b"\x00\x00\x01\x00" + struct.pack("<H", 1)
    entry = bytes([16, 16, 0, 0]) + struct.pack("<HHII", 1, 32, len(junk), 6 + 16)
    with pytest.raises(AssetError, match="not a PNG or BMP"):
        validate_favicon(header + entry + junk)


def test_webp_without_bitstream_rejected() -> None:
    vp8x = bytes(10)
    vp8x = vp8x[:4] + (3).to_bytes(3, "little") + (3).to_bytes(3, "little")
    chunk = b"VP8X" + struct.pack("<I", len(vp8x)) + vp8x
    body = b"WEBP" + chunk
    data = b"RIFF" + struct.pack("<I", len(body)) + body
    with pytest.raises(AssetError, match="no image bitstream"):
        validate_logo(data)


def _video(tmp_path: Path, name: str = "clip.mp4", *, audio_only: bool = False) -> bytes:
    """A tiny synthetic MP4/MOV generated offline with FFmpeg lavfi sources."""
    import subprocess

    path = tmp_path / name
    if audio_only:
        inputs = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1"]
    else:
        inputs = [
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=64x64:rate=10:duration=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo:d=1",
        ]
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", *inputs,
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )  # fmt: skip
    return path.read_bytes()


def test_validate_video_mp4(tmp_path: Path) -> None:
    assert validate_video(_video(tmp_path)) == "mp4"


def test_validate_video_mov(tmp_path: Path) -> None:
    data = bytearray(_video(tmp_path, "clip.mov"))
    assert bytes(data[4:8]) == b"ftyp"
    data[8:12] = b"qt  "
    assert validate_video(bytes(data)) == "mov"


def test_validate_video_rejects_invalid(tmp_path: Path) -> None:
    with pytest.raises(AssetError, match="empty"):
        validate_video(b"")
    with pytest.raises(AssetError, match="MP4 or QuickTime"):
        validate_video(b"not a video file at all")
    with pytest.raises(AssetError, match="200 MiB"):
        validate_video(b"\x00" * (MAX_VIDEO_ASSET_BYTES + 1))
    corrupt = bytearray(_video(tmp_path))
    del corrupt[len(corrupt) // 2 :]
    with pytest.raises(AssetError):
        validate_video(bytes(corrupt))


def test_validate_video_rejects_audio_only(tmp_path: Path) -> None:
    with pytest.raises(AssetError, match="no video stream"):
        validate_video(_video(tmp_path, "audio.mp4", audio_only=True))


def test_store_and_resolve_video_asset(tmp_path: Path) -> None:
    data = _video(tmp_path)
    ext = validate_video(data)
    ref = store_asset(tmp_path, data, ext)
    digest, stored_ext = parse_asset_ref(ref)
    assert stored_ext == "mp4"
    assert (tmp_path / "output-assets" / f"{digest}.mp4").read_bytes() == data
    resolved = resolve_output_asset_options({"intro_asset": ref, "outro_asset": ref}, tmp_path)
    assert "intro_asset" not in resolved
    assert resolved["intro_path"] == resolved["outro_path"]
    assert Path(str(resolved["intro_path"])).read_bytes() == data
