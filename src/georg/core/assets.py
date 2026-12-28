# SPDX-License-Identifier: AGPL-3.0-only
"""Validated public branding assets for output modules (ADR 0006 §7).

Admins upload small public images (logo, favicon) through `/admin/inputs-outputs`.
The bytes are validated structurally with the standard library — magic bytes alone
are never trusted — and stored content-addressed under `<data_dir>/output-assets/`.
Module configuration holds only a logical `asset:<sha256>:<ext>` reference; core
resolves that reference to a local path when constructing the output, so the output
module itself stays free of any data-directory knowledge beyond the resolved file it
is handed. Browser forms never carry filesystem paths.
"""

import json
import os
import re
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Final

from georg.core.errors import ConfigError

OUTPUT_ASSETS_DIR: Final = "output-assets"
MAX_LOGO_BYTES: Final = 256 * 1024
MAX_FAVICON_BYTES: Final = 64 * 1024
MAX_FONT_BYTES: Final = 512 * 1024
MAX_VIDEO_ASSET_BYTES: Final = 200 * 1024 * 1024
MAX_LOGO_DIMENSION: Final = 2048
MAX_FAVICON_DIMENSION: Final = 1024

LOGO_EXTENSIONS: Final = frozenset({"png", "webp"})
FAVICON_EXTENSIONS: Final = frozenset({"png", "ico"})
FONT_EXTENSIONS: Final = frozenset({"woff2"})
VIDEO_EXTENSIONS: Final = frozenset({"mp4", "mov"})

ASSET_REF_RE: Final = re.compile(r"^asset:([0-9a-f]{64}):(png|webp|ico|woff2|mp4|mov)$")

FFPROBE: Final = os.environ.get("GEORG_FFPROBE", "ffprobe")

_PNG_MAGIC: Final = b"\x89PNG\r\n\x1a\n"
_ICO_MAGIC: Final = b"\x00\x00\x01\x00"
_WOFF2_MAGIC: Final = b"wOF2"


class AssetError(ConfigError):
    """An uploaded branding asset is invalid; the message is shown to the admin."""


def _png_dimensions(data: bytes) -> tuple[int, int]:
    """Structural PNG validation: chunk chain, CRCs, IHDR first, IEND last,
    no trailing bytes. Returns (width, height). Raises AssetError."""
    if len(data) < 8 + 12 + 13 or not data.startswith(_PNG_MAGIC):
        raise AssetError("not a PNG file")
    offset = 8
    width = height = 0
    seen_ihdr = False
    seen_idat = False
    while True:
        if offset + 8 > len(data):
            raise AssetError("truncated PNG: missing IEND")
        (length,) = struct.unpack(">I", data[offset : offset + 4])
        chunk_type = data[offset + 4 : offset + 8]
        end = offset + 8 + length + 4
        if end > len(data):
            raise AssetError("truncated PNG chunk")
        payload = data[offset + 8 : offset + 8 + length]
        (crc,) = struct.unpack(">I", data[offset + 8 + length : end])
        if zlib.crc32(chunk_type + payload) & 0xFFFFFFFF != crc:
            raise AssetError("corrupt PNG chunk (CRC mismatch)")
        if not seen_ihdr:
            if chunk_type != b"IHDR" or length != 13:
                raise AssetError("malformed PNG: missing IHDR")
            width, height = struct.unpack(">II", payload[:8])
            if width == 0 or height == 0:
                raise AssetError("malformed PNG: zero dimensions")
            bit_depth, color_type = payload[8], payload[9]
            allowed_depths = {
                0: (1, 2, 4, 8, 16),
                2: (8, 16),
                3: (1, 2, 4, 8),
                4: (8, 16),
                6: (8, 16),
            }
            if color_type not in allowed_depths or bit_depth not in allowed_depths[color_type]:
                raise AssetError("malformed PNG: invalid bit depth or color type")
            if payload[10] != 0 or payload[11] != 0 or payload[12] not in (0, 1):
                raise AssetError("malformed PNG: unsupported compression or filter method")
            seen_ihdr = True
        elif seen_ihdr and chunk_type == b"IDAT":
            seen_idat = True
        if chunk_type == b"IEND" and seen_ihdr:
            if end != len(data):
                raise AssetError("unexpected data after PNG IEND")
            if not seen_idat:
                raise AssetError("malformed PNG: no image data")
            return width, height
        offset = end


def _webp_dimensions(data: bytes) -> tuple[int, int]:
    """Structural WebP validation: RIFF/WEBP envelope and a known image chunk."""
    if len(data) < 20 or not data.startswith(b"RIFF") or data[8:12] != b"WEBP":
        raise AssetError("not a WebP file")
    (riff_size,) = struct.unpack("<I", data[4:8])
    if riff_size + 8 > len(data):
        raise AssetError("truncated WebP file")
    chunk = data[12:16]
    (chunk_len,) = struct.unpack("<I", data[16:20])
    if chunk_len == 0:
        raise AssetError("malformed WebP: empty image chunk")
    if chunk == b"VP8 ":
        if len(data) < 30 or chunk_len < 10:
            raise AssetError("truncated WebP image data")
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if chunk == b"VP8L":
        if len(data) < 25 or chunk_len < 5:
            raise AssetError("truncated WebP image data")
        bits = struct.unpack("<I", data[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return width, height
    if chunk == b"VP8X":
        if len(data) < 30 or chunk_len < 10:
            raise AssetError("truncated WebP image data")
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        # VP8X is only the canvas: an actual bitstream chunk must follow it.
        offset = 20 + chunk_len + (chunk_len % 2)
        while offset + 8 <= len(data):
            kind = data[offset : offset + 4]
            (size,) = struct.unpack("<I", data[offset + 4 : offset + 8])
            if kind in (b"VP8 ", b"VP8L") and size > 0:
                return width, height
            offset += 8 + size + (size % 2)
        raise AssetError("malformed WebP: no image bitstream")
    raise AssetError("malformed WebP: unknown image chunk")


def _ico_check(data: bytes) -> None:
    """Structural ICO validation: header, entry count, entries inside the file."""
    if len(data) < 6 or not data.startswith(_ICO_MAGIC):
        raise AssetError("not an ICO file")
    (count,) = struct.unpack("<H", data[4:6])
    if count == 0 or count > 32:
        raise AssetError("malformed ICO: invalid image count")
    if len(data) < 6 + 16 * count:
        raise AssetError("truncated ICO directory")
    for index in range(count):
        entry = data[6 + 16 * index : 6 + 16 * (index + 1)]
        size, offset = struct.unpack("<II", entry[8:16])
        if size == 0 or offset + size > len(data):
            raise AssetError("malformed ICO: image data outside the file")
        payload = data[offset : offset + size]
        # ICO entries are either a PNG or a DIB (starting with a BITMAPINFOHEADER
        # whose size field is 40); anything else is not a displayable image.
        is_png = payload.startswith(_PNG_MAGIC)
        is_dib = len(payload) >= 4 and struct.unpack("<I", payload[:4])[0] == 40
        if not (is_png or is_dib):
            raise AssetError("malformed ICO: entry is not a PNG or BMP image")


def _dimensions_ok(width: int, height: int, maximum: int, label: str) -> None:
    if width > maximum or height > maximum:
        raise AssetError(f"{label} is {width}x{height} pixels; the limit is {maximum}x{maximum}")


def validate_logo(data: bytes) -> str:
    """Validate logo bytes; return the extension ("png" or "webp"). Raises AssetError."""
    if not data:
        raise AssetError("the logo file is empty")
    if len(data) > MAX_LOGO_BYTES:
        raise AssetError(f"the logo is larger than {MAX_LOGO_BYTES // 1024} KiB")
    if data.startswith(_PNG_MAGIC):
        width, height = _png_dimensions(data)
        _dimensions_ok(width, height, MAX_LOGO_DIMENSION, "the logo")
        return "png"
    if data.startswith(b"RIFF"):
        width, height = _webp_dimensions(data)
        _dimensions_ok(width, height, MAX_LOGO_DIMENSION, "the logo")
        return "webp"
    raise AssetError("the logo must be a PNG or WebP image (SVG is not supported)")


def validate_favicon(data: bytes) -> str:
    """Validate favicon bytes; return the extension ("png" or "ico"). Raises AssetError."""
    if not data:
        raise AssetError("the favicon file is empty")
    if len(data) > MAX_FAVICON_BYTES:
        raise AssetError(f"the favicon is larger than {MAX_FAVICON_BYTES // 1024} KiB")
    if data.startswith(_PNG_MAGIC):
        width, height = _png_dimensions(data)
        _dimensions_ok(width, height, MAX_FAVICON_DIMENSION, "the favicon")
        return "png"
    if data.startswith(_ICO_MAGIC):
        _ico_check(data)
        return "ico"
    raise AssetError("the favicon must be a PNG or ICO image")


def validate_font(data: bytes) -> str:
    """Validate self-hosted WOFF2 font bytes; return "woff2". Raises AssetError."""
    if not data:
        raise AssetError("the font file is empty")
    if len(data) > MAX_FONT_BYTES:
        raise AssetError(f"the font is larger than {MAX_FONT_BYTES // 1024} KiB")
    if not data.startswith(_WOFF2_MAGIC):
        raise AssetError("the font must be a WOFF2 file")
    if len(data) < 48:
        raise AssetError("truncated WOFF2 header")
    return "woff2"


def validate_video(data: bytes) -> str:
    """Validate intro/outro video bytes structurally with ffprobe; return the
    extension ("mp4" or "mov"). Raises AssetError.

    The container brand only decides the stored extension: validity comes from
    ffprobe confirming a decodable video stream with non-zero duration and
    dimensions, never from magic bytes alone.
    """
    if not data:
        raise AssetError("the video file is empty")
    if len(data) > MAX_VIDEO_ASSET_BYTES:
        raise AssetError(f"the video is larger than {MAX_VIDEO_ASSET_BYTES // 1024 // 1024} MiB")
    if len(data) < 12 or data[4:8] != b"ftyp":
        raise AssetError("the video must be an MP4 or QuickTime (.mov) file")
    brand = data[8:12]
    ext = "mov" if brand == b"qt  " else "mp4"
    suffix = f".{ext}"
    with tempfile.NamedTemporaryFile(suffix=suffix) as tmp:
        tmp.write(data)
        tmp.flush()
        try:
            proc = subprocess.run(
                [
                    FFPROBE,
                    "-v",
                    "error",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                    tmp.name,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError as exc:
            raise AssetError("ffprobe is not installed; cannot validate video uploads") from exc
    if proc.returncode != 0:
        raise AssetError("the video file is corrupt or unreadable")
    try:
        probed = json.loads(proc.stdout)
    except ValueError:
        raise AssetError("the video file is corrupt or unreadable") from None
    streams = probed.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise AssetError("the file has no video stream")
    try:
        width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    except (TypeError, ValueError):
        width, height = 0, 0
    if width <= 0 or height <= 0:
        raise AssetError("the video stream has no valid dimensions")
    duration = 0.0
    for candidate in (
        video.get("duration"),
        (probed.get("format") or {}).get("duration"),
    ):
        try:
            duration = max(duration, float(candidate or 0))
        except (TypeError, ValueError):
            continue
    if duration <= 0:
        raise AssetError("the video has no playable duration")
    return ext


def assets_root(data_dir: Path) -> Path:
    return data_dir / OUTPUT_ASSETS_DIR


def store_asset(data_dir: Path, data: bytes, ext: str) -> str:
    """Write validated bytes content-addressed under `<data_dir>/output-assets/`;
    return the logical `asset:<sha256>:<ext>` reference. Writing the same content
    again is a no-op."""
    import hashlib

    digest = hashlib.sha256(data).hexdigest()
    root = assets_root(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{digest}.{ext}"
    if not path.is_file():
        tmp = root / f".{digest}.tmp"
        tmp.write_bytes(data)
        tmp.replace(path)
    return f"asset:{digest}:{ext}"


def parse_asset_ref(ref: str) -> tuple[str, str]:
    """Parse a strict `asset:<sha256>:<ext>` reference; raise ConfigError otherwise."""
    match = ASSET_REF_RE.match(ref)
    if match is None:
        raise ConfigError(f"malformed asset reference {ref!r}")
    return match.group(1), match.group(2)


def resolve_asset_ref(data_dir: Path, ref: str) -> Path:
    """The local path of a logical asset reference, confined to `output-assets/`."""
    digest, ext = parse_asset_ref(ref)
    return assets_root(data_dir) / f"{digest}.{ext}"


def is_asset_ref(value: object) -> bool:
    return isinstance(value, str) and value.startswith("asset:")


def resolve_output_asset_options(options: dict[str, object], data_dir: Path) -> dict[str, object]:
    """Replace `<name>_asset` logical references with `<name>_path` local paths.

    Runs in core just before module construction, analogous to `dbsecret:`
    resolution. References are strict `asset:<sha256>:<ext>` values confined to
    `<data_dir>/output-assets/`; anything else is rejected rather than treated
    as a filesystem path.
    """
    resolved = dict(options)
    for key in list(resolved):
        if not key.endswith("_asset"):
            continue
        value = resolved.pop(key)
        if value in (None, ""):
            continue
        if not is_asset_ref(value):
            raise ConfigError(f"{key} must be a managed asset reference, not a filesystem path")
        path = resolve_asset_ref(data_dir, str(value))
        if not path.is_file():
            raise ConfigError(
                f"{key} references asset {value}, which is missing from output-assets "
                "(re-upload it in Inputs & Outputs)"
            )
        resolved[f"{key[: -len('_asset')]}_path"] = str(path)
    return resolved
