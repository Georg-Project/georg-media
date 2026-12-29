# SPDX-License-Identifier: AGPL-3.0-only
"""Deterministic theme CSS generation for the static archive.

Colors come only from validated `#RRGGBB` tokens; fonts come only from curated
system-font presets. Generated CSS never contains user-supplied free text, so the
stylesheet can be an immutable external file and pages need no inline styles.
"""

import struct
import zlib

from georg.modules.outputs.static_archive.options import (
    StaticArchiveOptions,
    contrast_ratio,
    relative_luminance,
)

_SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
_SERIF = "Georgia, 'Times New Roman', Times, serif"

FONT_STACKS = {
    "system_serif": {
        "body": _SERIF,
        "heading": _SERIF,
        "ui": _SANS,
    },
    "system_sans": {
        "body": _SANS,
        "heading": _SANS,
        "ui": _SANS,
    },
    "classic_pairing": {
        "body": _SERIF,
        "heading": _SERIF,
        "ui": _SANS,
    },
}
DEFAULT_SURFACE = "#f6f3ed"


def effective_surface(options: StaticArchiveOptions) -> str:
    """Surface color harmonized with a discovered warm paper background.

    The neutral archive default predates automatic paper-background discovery.
    When it is still unchanged and the discovered reading background is tinted,
    derive a nearly imperceptible tint from that paper color instead of putting
    cool gray cards on warm paper. Explicit surface overrides are never altered.
    """
    if options.background != "#ffffff" and options.surface == DEFAULT_SURFACE:
        return _mix(options.background, options.text, 0.05)
    return options.surface


def _font_stack(discovered: str | None, fallback: str) -> str:
    return f"'{discovered}', {fallback}" if discovered else fallback


def _font_face(family: str, url: str) -> list[str]:
    return [
        "@font-face {",
        f"  font-family: '{family}';",
        f'  src: url("{url}") format("woff2");',
        "  font-weight: 400;",
        "  font-style: normal;",
        "  font-display: swap;",
        "}",
        "",
    ]


def _mix(hex_color: str, other: str, amount: float) -> str:
    """Deterministic blend of two #RRGGBB colors; `amount` is the share of `other`."""
    a = [int(hex_color[i : i + 2], 16) for i in (1, 3, 5)]
    b = [int(other[i : i + 2], 16) for i in (1, 3, 5)]
    mixed = [round(x + (y - x) * amount) for x, y in zip(a, b, strict=True)]
    return "#" + "".join(f"{c:02x}" for c in mixed)


def _paeth_predictor(left: int, up: int, upper_left: int) -> int:
    estimate = left + up - upper_left
    distances = (abs(estimate - left), abs(estimate - up), abs(estimate - upper_left))
    if distances[0] <= distances[1] and distances[0] <= distances[2]:
        return left
    if distances[1] <= distances[2]:
        return up
    return upper_left


def _unfilter_png_rows(raw: bytes, *, width: int, height: int, bpp: int) -> list[bytes] | None:
    stride = width * bpp
    if len(raw) != (stride + 1) * height:
        return None
    rows: list[bytes] = []
    previous = bytearray(stride)
    offset = 0
    for _y in range(height):
        filter_type = raw[offset]
        row = bytearray(raw[offset + 1 : offset + 1 + stride])
        offset += stride + 1
        if filter_type == 0:
            pass
        elif filter_type == 1:
            for index in range(stride):
                left = row[index - bpp] if index >= bpp else 0
                row[index] = (row[index] + left) & 0xFF
        elif filter_type == 2:
            for index in range(stride):
                row[index] = (row[index] + previous[index]) & 0xFF
        elif filter_type == 3:
            for index in range(stride):
                left = row[index - bpp] if index >= bpp else 0
                row[index] = (row[index] + (left + previous[index]) // 2) & 0xFF
        elif filter_type == 4:
            for index in range(stride):
                left = row[index - bpp] if index >= bpp else 0
                upper_left = previous[index - bpp] if index >= bpp else 0
                row[index] = (
                    row[index] + _paeth_predictor(left, previous[index], upper_left)
                ) & 0xFF
        else:
            return None
        rows.append(bytes(row))
        previous = row
    return rows


def _linear_channel(byte: int) -> float:
    channel = byte / 255
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def _inflate_bounded(data: bytes, max_length: int) -> bytes | None:
    decompressor = zlib.decompressobj()
    inflated = decompressor.decompress(data, max_length + 1)
    if (
        len(inflated) > max_length
        or decompressor.unconsumed_tail
        or not decompressor.eof
        or decompressor.flush()
    ):
        return None
    return inflated


_MAX_INSPECTION_PIXELS = 2048 * 2048


def is_light_transparent_png(data: bytes) -> bool:
    """Whether PNG bytes look like light artwork meant for a dark header.

    Only non-interlaced 8-bit RGBA, grayscale-alpha, and indexed PNGs with a
    transparency table are inspected. Opaque, interlaced, non-PNG, malformed, or
    unsupported images return False rather than affecting the theme.
    """
    if len(data) < 8 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return False
    try:
        offset = 8
        ihdr: bytes | None = None
        palette: bytes | None = None
        transparency: bytes | None = None
        compressed = bytearray()
        while offset + 12 <= len(data):
            length = struct.unpack(">I", data[offset : offset + 4])[0]
            kind = data[offset + 4 : offset + 8]
            end = offset + 8 + length
            if end + 4 > len(data):
                return False
            payload = data[offset + 8 : end]
            expected_crc = struct.unpack(">I", data[end : end + 4])[0]
            if zlib.crc32(kind + payload) & 0xFFFFFFFF != expected_crc:
                return False
            if kind == b"IHDR":
                ihdr = payload
            elif kind == b"PLTE":
                palette = payload
            elif kind == b"tRNS":
                transparency = payload
            elif kind == b"IDAT":
                compressed.extend(payload)
            elif kind == b"IEND":
                break
            offset = end + 4

        if ihdr is None or len(ihdr) != 13 or not compressed:
            return False
        width, height, bit_depth, color_type, compression, png_filter, interlace = struct.unpack(
            ">IIBBBBB", ihdr
        )
        if (
            width == 0
            or height == 0
            or width * height > _MAX_INSPECTION_PIXELS
            or bit_depth != 8
            or compression != 0
            or png_filter != 0
            or interlace != 0
        ):
            return False
        if color_type == 6:
            bpp = 4
        elif color_type == 4:
            bpp = 2
        elif color_type == 3:
            bpp = 1
            if palette is None or len(palette) % 3 or transparency is None:
                return False
        else:
            return False

        expected_size = (width * bpp + 1) * height
        inflated = _inflate_bounded(bytes(compressed), expected_size)
        if inflated is None:
            return False
        rows = _unfilter_png_rows(inflated, width=width, height=height, bpp=bpp)
        if rows is None:
            return False

        transparent = 0
        opaque = 0
        luminance_sum = 0.0
        for row in rows:
            for x in range(width):
                base = x * bpp
                if color_type == 6:
                    red, green, blue, alpha = row[base : base + 4]
                elif color_type == 4:
                    gray, alpha = row[base : base + 2]
                    red = green = blue = gray
                else:
                    assert palette is not None
                    assert transparency is not None
                    index = row[base]
                    if index * 3 + 2 >= len(palette):
                        return False
                    red, green, blue = palette[index * 3 : index * 3 + 3]
                    alpha = transparency[index] if index < len(transparency) else 255
                if alpha == 0:
                    transparent += 1
                elif alpha == 255:
                    opaque += 1
                    luminance_sum += (
                        0.2126 * _linear_channel(red)
                        + 0.7152 * _linear_channel(green)
                        + 0.0722 * _linear_channel(blue)
                    )
        total = width * height
        return opaque > 0 and transparent / total >= 0.15 and luminance_sum / opaque >= 0.65
    except (IndexError, struct.error, zlib.error, ValueError):
        return False


def _dark_header_background(accent: str) -> str:
    if contrast_ratio(accent, "#ffffff") >= 4.5:
        return accent
    for step in range(1, 21):
        candidate = _mix(accent, "#0f172a", step / 20)
        if contrast_ratio(candidate, "#ffffff") >= 4.5:
            return candidate
    return "#1b2430"


def theme_css(
    options: StaticArchiveOptions,
    *,
    logo_on_dark: bool = False,
    body_woff2_url: str | None = None,
    heading_woff2_url: str | None = None,
) -> str:
    """The complete generated stylesheet; deterministic for fixed options."""
    preset_fonts = FONT_STACKS[options.font_preset]
    fonts = {
        "body": _font_stack(options.body_font_family, preset_fonts["body"]),
        "heading": _font_stack(options.heading_font_family, preset_fonts["heading"]),
        "ui": preset_fonts["ui"],
    }
    surface = effective_surface(options)
    hover = _mix(options.accent, options.text, 0.25)
    border = _mix(surface, options.text, 0.18)
    focus = options.accent
    dark_header = logo_on_dark and relative_luminance(surface) > 0.4
    header_background = _dark_header_background(options.accent) if dark_header else "var(--surface)"
    header_border = (
        "1px solid rgba(255, 255, 255, 0.18)" if dark_header else "1px solid var(--border)"
    )
    header_color = "#ffffff" if dark_header else "inherit"
    font_face_lines: list[str] = []
    if options.body_font_family and body_woff2_url:
        font_face_lines.extend(_font_face(options.body_font_family, body_woff2_url))
    if (
        options.heading_font_family
        and heading_woff2_url
        and options.heading_font_family != options.body_font_family
    ):
        font_face_lines.extend(_font_face(options.heading_font_family, heading_woff2_url))
    font_size = (
        f"  font-size: {options.body_font_size_px}px;" if options.body_font_size_px else None
    )
    lines = [
        *font_face_lines,
        ":root {",
        f"  --accent: {options.accent};",
        f"  --accent-hover: {hover};",
        f"  --background: {options.background};",
        f"  --surface: {surface};",
        f"  --text: {options.text};",
        f"  --muted-text: {options.muted_text};",
        f"  --border: {border};",
        f"  --focus: {focus};",
        "}",
        "*, *::before, *::after { box-sizing: border-box; }",
        "body {",
        "  margin: 0;",
        "  background: var(--background);",
        "  color: var(--text);",
        f"  font-family: {fonts['body']};",
        "  line-height: 1.6;",
        *([font_size] if font_size else []),
        "}",
        "h1, h2, h3 {",
        f"  font-family: {fonts['heading']};",
        "  line-height: 1.25;",
        "}",
        "a { color: var(--accent); }",
        "a:hover { color: var(--accent-hover); }",
        "a:focus-visible, button:focus-visible, input:focus-visible, audio:focus-visible {",
        "  outline: 2px solid var(--focus);",
        "  outline-offset: 2px;",
        "}",
        ".site-header {",
        f"  background: {header_background};",
        f"  border-bottom: {header_border};",
        f"  color: {header_color};",
        "  padding: 1.25rem 1.5rem 1.1rem;",
        "  text-align: center;",
        "}",
        ".header-branding {",
        "  display: flex;",
        "  align-items: center;",
        "  flex-direction: column;",
        "  gap: 0.5rem;",
        "}",
        ".site-header img.logo {",
        "  display: block;",
        "  max-height: 3.5rem;",
        "  max-width: min(100%, 24rem);",
        "  width: auto;",
        "  height: auto;",
        "  padding: 0.2rem 0.4rem;",
        "}",
        ".site-nav {",
        f"  font-family: {fonts['ui']};",
        "  display: flex;",
        "  gap: 1rem;",
        "  flex-wrap: wrap;",
        "  justify-content: center;",
        "  margin-top: 0.85rem;",
        "}",
        ".site-nav:first-child { margin-top: 0; }",
        ".church-link {",
        f"  font-family: {fonts['ui']};",
        "  display: inline-block;",
        "  font-size: 0.9rem;",
        "}",
        "main {",
        "  max-width: 54rem;",
        "  margin: 0 auto;",
        "  padding: 0.75rem 1rem;",
        "}",
        ".sermon-list { list-style: none; padding: 0; margin: 0.5rem 0; }",
        ".sermon-list li {",
        "  border-bottom: 1px solid var(--border);",
        "  padding: 0.45rem 0;",
        "}",
        ".sermon-entry .entry-main {",
        "  display: flex;",
        "  align-items: flex-start;",
        "  gap: 0.55rem;",
        "}",
        ".sermon-entry .entry-text { flex: 1; min-width: 0; }",
        ".entry-title {",
        "  font-size: 1.05rem;",
        "  margin: 0 0 0.1rem;",
        "  line-height: 1.3;",
        "}",
        ".entry-meta, .teaser, .topic-chips { margin: 0.12rem 0; }",
        ".teaser { line-height: 1.45; }",
        ".play-button, .play-button-spacer {",
        "  box-sizing: border-box;",
        "  flex: 0 0 auto;",
        "  min-width: 4.5rem;",
        "  min-height: 1.8rem;",
        "  padding: 0.2rem 0.55rem;",
        "  border: 1px solid transparent;",
        "}",
        ".play-button {",
        f"  font-family: {fonts['ui']};",
        "  text-align: center;",
        "  border-color: var(--accent);",
        "  border-radius: 999px;",
        "  background: var(--background);",
        "  color: var(--text);",
        "  font-size: 0.78rem;",
        "  cursor: pointer;",
        "}",
        ".play-button-spacer {",
        "  visibility: hidden;",
        "}",
        ".play-button.playing, .play-button:hover {",
        "  background: var(--surface);",
        "}",
        ".topic-chip {",
        f"  font-family: {fonts['ui']};",
        "  display: inline-block;",
        "  border: 1px solid var(--border);",
        "  border-radius: 999px;",
        "  font-size: 0.78rem;",
        "  line-height: 1.2;",
        "  margin: 0 0.25rem 0.15rem 0;",
        "  padding: 0.12rem 0.45rem;",
        "  text-decoration: none;",
        "}",
        ".meta {",
        f"  font-family: {fonts['ui']};",
        "  color: var(--muted-text);",
        "  font-size: 0.9rem;",
        "}",
        ".audio-player { width: 100%; margin: 1rem 0; }",
        ".video-player {",
        "  display: block;",
        "  width: 100%;",
        "  max-width: 100%;",
        "  aspect-ratio: 16 / 9;",
        "  margin: 1rem 0;",
        "  border-radius: 0.5rem;",
        "  background: #000;",
        "}",
        ".sermon-actions { margin: 0.5rem 0 1rem; }",
        ".bulletin-link {",
        f"  font-family: {fonts['ui']};",
        "  display: inline-block;",
        "  border: 1px solid var(--accent);",
        "  border-radius: 999px;",
        "  padding: 0.3rem 0.8rem;",
        "  background: var(--background);",
        "  color: var(--text);",
        "  font-size: 0.85rem;",
        "  text-decoration: none;",
        "}",
        ".bulletin-link:hover {",
        "  background: var(--surface);",
        "}",
        ".transcript {",
        "  margin-top: 1.5rem;",
        "  background: var(--background);",
        "}",
        ".tombstone-note {",
        "  background: var(--surface);",
        "  border: 1px solid var(--border);",
        "  padding: 1rem;",
        "}",
        ".site-footer {",
        f"  font-family: {fonts['ui']};",
        "  color: var(--muted-text);",
        "  font-size: 0.85rem;",
        "  border-top: 1px solid var(--border);",
        "  margin-top: 2rem;",
        "  padding: 1rem;",
        "  text-align: center;",
        "}",
        "#search-input {",
        "  width: 100%;",
        "  padding: 0.5rem;",
        "  font-size: 1rem;",
        "  border: 1px solid var(--border);",
        "  background: var(--background);",
        "  color: var(--text);",
        "}",
        ".scripture-readings { margin: 1rem 0; }",
        ".scripture-readings details {",
        "  background: var(--surface);",
        "  border: 1px solid var(--border);",
        "  border-radius: 0.35rem;",
        "  margin: 0.5rem 0;",
        "  padding: 0.55rem 0.85rem;",
        "}",
        ".scripture-readings summary {",
        "  cursor: pointer;",
        f"  font-family: {fonts['ui']};",
        "  font-weight: 600;",
        "}",
        ".scripture-readings summary .muted, .scripture-attribution {",
        "  color: var(--muted-text);",
        "  font-weight: 400;",
        "  font-size: 0.85rem;",
        "}",
        ".scripture-readings summary .scripture-more {",
        "  margin-left: 0.65rem;",
        "  font-weight: 400;",
        "  font-size: 0.85rem;",
        "}",
        ".scripture-readings .verses { margin: 0.6rem 0 0.2rem; }",
        ".verse-num {",
        "  color: var(--accent);",
        f"  font-family: {fonts['ui']};",
        "  font-size: 0.72em;",
        "  padding: 0 0.15rem;",
        "}",
        ".scripture-attribution { margin: 0.35rem 0 0; }",
        "#search-results { list-style: none; padding: 0; }",
        "",
    ]
    if dark_header:
        lines.extend(
            [
                ".site-header a { color: #ffffff; }",
                ".site-header a:hover { color: #e2e8f0; }",
                ".site-header a:focus-visible { outline-color: #ffffff; }",
                "",
            ]
        )
    return "\n".join(lines)
