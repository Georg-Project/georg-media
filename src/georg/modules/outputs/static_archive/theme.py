# SPDX-License-Identifier: AGPL-3.0-only
"""Deterministic theme CSS generation for the static archive.

Colors come only from validated `#RRGGBB` tokens; fonts come only from curated
system-font presets. Generated CSS never contains user-supplied free text, so the
stylesheet can be an immutable external file and pages need no inline styles.
"""

from georg.modules.outputs.static_archive.options import StaticArchiveOptions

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


def _mix(hex_color: str, other: str, amount: float) -> str:
    """Deterministic blend of two #RRGGBB colors; `amount` is the share of `other`."""
    a = [int(hex_color[i : i + 2], 16) for i in (1, 3, 5)]
    b = [int(other[i : i + 2], 16) for i in (1, 3, 5)]
    mixed = [round(x + (y - x) * amount) for x, y in zip(a, b, strict=True)]
    return "#" + "".join(f"{c:02x}" for c in mixed)


def theme_css(options: StaticArchiveOptions) -> str:
    """The complete generated stylesheet; deterministic for fixed options."""
    fonts = FONT_STACKS[options.font_preset]
    hover = _mix(options.accent, options.text, 0.25)
    border = _mix(options.surface, options.text, 0.18)
    focus = options.accent
    lines = [
        ":root {",
        f"  --accent: {options.accent};",
        f"  --accent-hover: {hover};",
        f"  --background: {options.background};",
        f"  --surface: {options.surface};",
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
        "  background: var(--surface);",
        "  border-bottom: 1px solid var(--border);",
        "  padding: 0.85rem 1rem;",
        "  text-align: center;",
        "}",
        ".header-branding {",
        "  display: flex;",
        "  align-items: center;",
        "  flex-direction: column;",
        "  gap: 0.35rem;",
        "}",
        ".site-header img.logo { max-height: 3rem; width: auto; }",
        ".site-nav {",
        f"  font-family: {fonts['ui']};",
        "  display: flex;",
        "  gap: 1rem;",
        "  flex-wrap: wrap;",
        "  justify-content: center;",
        "  margin-top: 0.65rem;",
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
        ".play-button {",
        f"  font-family: {fonts['ui']};",
        "  flex: 0 0 auto;",
        "  min-width: 4.5rem;",
        "  min-height: 1.8rem;",
        "  text-align: center;",
        "  border: 1px solid var(--accent);",
        "  border-radius: 999px;",
        "  background: var(--background);",
        "  color: var(--text);",
        "  font-size: 0.78rem;",
        "  cursor: pointer;",
        "  padding: 0.2rem 0.55rem;",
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
        ".transcript { margin-top: 1.5rem; }",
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
        "#search-results { list-style: none; padding: 0; }",
        "",
    ]
    return "\n".join(lines)
