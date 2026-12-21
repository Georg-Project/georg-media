# SPDX-License-Identifier: AGPL-3.0-only
"""Deterministic, safe HTML/XML/JSON generation for the static archive.

All metadata and transcript text is untrusted: everything is HTML-escaped, raw HTML
in Markdown is never emitted, and link URLs are restricted to safe schemes. Output
is byte-deterministic for fixed input so unchanged objects can be skipped on publish.
"""

import hashlib
import html
import json
import re
import unicodedata
from dataclasses import dataclass
from email.utils import format_datetime
from typing import Any
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape as xml_escape

from georg.modules.outputs.static_archive.options import StaticArchiveOptions

_SAFE_SCHEMES = frozenset({"https", "http", "mailto"})
_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_MD_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_MD_ITALIC = re.compile(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])")
_HEADING = re.compile(r"^(#{1,4})\s+(.*)$")
_SLUG_UNSAFE = re.compile(r"[^a-z0-9]+")
_DASHES = re.compile("[-\u2011\u2012\u2013\u2014\u2212]")


def slugify(text: str, max_length: int = 60) -> str:
    slug = _SLUG_UNSAFE.sub("-", text.lower()).strip("-")
    return slug[:max_length].rstrip("-") or "sermon"


def normalize_scripture(reference: str) -> str:
    """Conservative canonical form used for grouping exact Scripture references."""
    collapsed = " ".join(reference.split()).lower()
    return _DASHES.sub("-", collapsed)


def scripture_key(reference: str) -> str:
    return slugify(normalize_scripture(reference), max_length=80)


def safe_href(url: str) -> str | None:
    """The URL if its scheme is safe for public pages, else None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() in _SAFE_SCHEMES:
        return url
    if not parts.scheme and not url.startswith("//"):
        return url  # relative/archive-internal link
    return None


def _inline(text: str) -> str:
    """Escaped inline Markdown: links, bold, italic. Raw HTML is never emitted."""

    def link(match: re.Match[str]) -> str:
        label, url = match.group(1), match.group(2)
        href = safe_href(url)
        if href is None:
            return html.escape(label)
        return f'<a href="{html.escape(href, quote=True)}">{html.escape(label)}</a>'

    placeholders: list[str] = []

    def stash(match: re.Match[str]) -> str:
        placeholders.append(link(match))
        return f"\x00{len(placeholders) - 1}\x00"

    stashed = _MD_LINK.sub(stash, text)
    escaped = html.escape(stashed, quote=False)
    escaped = _MD_BOLD.sub(r"<strong>\1</strong>", escaped)
    escaped = _MD_ITALIC.sub(r"<em>\1</em>", escaped)

    def restore(match: re.Match[str]) -> str:
        return placeholders[int(match.group(1))]

    return re.sub("\x00(\\d+)\x00", restore, escaped)


def markdown_html(markdown: str) -> str:
    """Render a conservative Markdown subset to safe HTML.

    Supports headings, paragraphs, unordered lists, links, bold and italic.
    Everything else is plain escaped text; raw HTML is always inert.
    """
    out: list[str] = []
    for block in re.split(r"\n\s*\n", markdown.strip()):
        lines = block.split("\n")
        first = lines[0] if lines else ""
        heading = _HEADING.match(first)
        if heading and len(lines) == 1:
            level = min(len(heading.group(1)) + 1, 4) + 1  # h2..h5 inside pages
            out.append(f"<h{level}>{_inline(heading.group(2).strip())}</h{level}>")
        elif all(line.lstrip().startswith(("- ", "* ")) for line in lines if line.strip()):
            items = "".join(
                f"<li>{_inline(line.lstrip()[2:].strip())}</li>" for line in lines if line.strip()
            )
            out.append(f"<ul>{items}</ul>")
        else:
            text = " ".join(line.strip() for line in lines)
            if text:
                out.append(f"<p>{_inline(text)}</p>")
    return "\n".join(out)


def normalize_text(text: str) -> str:
    """Unicode-insensitive lowercase form for search indexing."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return stripped.lower()


_TOKEN = re.compile(r"[a-z0-9]+")


def tokenize(text: str) -> list[str]:
    return _TOKEN.findall(normalize_text(text))


def short_hash(data: bytes | str, length: int = 8) -> str:
    raw = data.encode() if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()[:length]


def state_key_encoded(publication_key: str) -> str:
    return quote(publication_key, safe="")


@dataclass(frozen=True)
class Branding:
    """Hashed immutable asset keys the shell pages reference (prefix-relative)."""

    theme_css_key: str
    search_js_key: str | None
    logo_key: str | None
    logo_mime: str
    favicon_key: str | None
    favicon_mime: str


def esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def page_shell(
    options: StaticArchiveOptions,
    branding: Branding,
    *,
    title: str,
    body: str,
    depth: int = 0,
    noindex: bool = False,
) -> bytes:
    """The shared page frame. `depth` is how many directories below the site root the
    page lives, so relative links to root-level assets stay valid for both the
    directory-rewrite URL and the index.html form."""
    root = "../" * depth
    logo = ""
    if branding.logo_key:
        logo = (
            f'<img class="logo" src="{root}{esc(branding.logo_key)}" '
            f'alt="{esc(options.church_name)}">'
        )
    church_link = ""
    if options.church_url and safe_href(options.church_url):
        church_link = (
            f'<a class="church-link" href="{esc(options.church_url)}">'
            f"Back to {esc(options.church_name)}</a>"
        )
    favicon = ""
    if branding.favicon_key:
        favicon = (
            f'<link rel="icon" type="{esc(branding.favicon_mime)}" '
            f'href="{root}{esc(branding.favicon_key)}">'
        )
    robots = '<meta name="robots" content="noindex">\n' if noindex else ""
    nav = (
        f'<nav class="site-nav">'
        f'<a href="{root}index.html">Sermons</a>'
        f'<a href="{root}preachers/index.html">Preachers</a>'
        f'<a href="{root}series/index.html">Series</a>'
        f'<a href="{root}years/index.html">Years</a>'
        f'<a href="{root}scripture/index.html">Scripture</a>'
        f'<a href="{root}search/index.html">Search</a>'
        f"</nav>"
    )
    document = f"""<!DOCTYPE html>
<html lang="{esc(options.feed_language)}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{robots}<title>{esc(title)} — {esc(options.archive_title)}</title>
<link rel="stylesheet" href="{root}{esc(branding.theme_css_key)}">
{favicon}
</head>
<body>
<header class="site-header">
<div class="branding">{logo}<div><strong>{esc(options.archive_title)}</strong><br>
<span class="meta">{esc(options.church_name)}</span></div></div>
{church_link}
{nav}
</header>
<main>
{body}
</main>
<footer class="site-footer">{esc(options.church_name)}</footer>
</body>
</html>
"""
    return document.encode()


def sermon_url(options: StaticArchiveOptions, canonical_path: str) -> str:
    return f"{options.base}/{canonical_path}"


def audio_url(options: StaticArchiveOptions, audio_key: str) -> str:
    return f"{options.base}/{audio_key}"


def audio_src(options: StaticArchiveOptions, audio: dict[str, Any]) -> str | None:
    """The public audio URL of one state's audio object.

    External legacy audio keeps its captured immutable public URL verbatim — the
    archive base URL is never prepended to an absolute external URL.
    """
    if audio.get("external"):
        url = audio.get("url")
        return str(url) if url else None
    key = audio.get("key")
    return audio_url(options, str(key)) if key else None


def sermon_page(
    options: StaticArchiveOptions,
    branding: Branding,
    state: dict[str, Any],
) -> bytes:
    meta = state["metadata"]
    title = meta.get("title") or "Untitled sermon"
    details: list[str] = []
    if state.get("service_date"):
        details.append(esc(state["service_date"]))
    if meta.get("preacher"):
        details.append(esc(meta["preacher"]))
    if meta.get("series"):
        details.append(esc(meta["series"]))
    if meta.get("occasion"):
        details.append(esc(meta["occasion"]))
    meta_line = f'<p class="meta">{" · ".join(details)}</p>' if details else ""
    scripture = ""
    if meta.get("scripture"):
        refs = "".join(f"<li>{esc(ref)}</li>" for ref in meta["scripture"])
        scripture = f"<h3>Scripture</h3>\n<ul>{refs}</ul>"
    audio = state.get("audio")
    player = ""
    if audio:
        src = audio_src(options, audio)
        if src:
            player = (
                f'<audio class="audio-player" controls preload="metadata" src="{esc(src)}"></audio>'
            )
        if audio.get("duration_ms"):
            minutes = round(audio["duration_ms"] / 60000)
            player += f'\n<p class="meta">{minutes} min</p>'
    summary = ""
    if state.get("summary"):
        summary = f"<p>{esc(state['summary'])}</p>"
    transcript = ""
    if state.get("transcript_markdown"):
        rendered = markdown_html(state["transcript_markdown"])
        transcript = f'<section class="transcript"><h2>Transcript</h2>\n{rendered}</section>'
    body = (
        f"<article>\n<h1>{esc(title)}</h1>\n{meta_line}\n{summary}\n{scripture}\n"
        f"{player}\n{transcript}\n</article>"
    )
    return page_shell(options, branding, title=title, body=body, depth=3)


def tombstone_page(
    options: StaticArchiveOptions,
    branding: Branding,
    state: dict[str, Any],
) -> bytes:
    meta = state.get("metadata") or {}
    title = meta.get("title") or "Sermon"
    body = (
        f"<h1>{esc(title)}</h1>\n"
        '<div class="tombstone-note"><p>This sermon is no longer available.</p></div>'
    )
    return page_shell(options, branding, title=title, body=body, depth=3, noindex=True)


def _sermon_link(state: dict[str, Any], root: str) -> str:
    title = (state.get("metadata") or {}).get("title") or "Untitled sermon"
    return f'<a href="{root}{esc(state["canonical_path"])}index.html">{esc(title)}</a>'


def _sermon_entries(states: list[dict[str, Any]], root: str) -> str:
    items = []
    for state in sorted(
        states, key=lambda s: (s.get("service_date") or "", s.get("slug") or ""), reverse=True
    ):
        meta = state.get("metadata") or {}
        bits = [b for b in (state.get("service_date"), meta.get("preacher")) if b]
        detail = f' <span class="meta">{esc(" · ".join(bits))}</span>' if bits else ""
        items.append(f"<li>{_sermon_link(state, root)}{detail}</li>")
    return f'<ul class="sermon-list">{"".join(items)}</ul>' if items else "<p>No sermons yet.</p>"


def home_page(
    options: StaticArchiveOptions,
    branding: Branding,
    states: list[dict[str, Any]],
) -> bytes:
    body = f"<h1>{esc(options.archive_title)}</h1>\n{_sermon_entries(states, '')}"
    return page_shell(options, branding, title=options.archive_title, body=body)


def browse_index_page(
    options: StaticArchiveOptions,
    branding: Branding,
    *,
    kind: str,
    groups: dict[str, list[dict[str, Any]]],
    labels: dict[str, str],
    depth: int,
) -> bytes:
    """Index of browse groups (e.g. all preachers), or one group's sermons."""
    root = "../" * depth
    if labels:
        items = "".join(
            f'<li><a href="{root}{kind}/{esc(key)}/index.html">{esc(label)}</a>'
            f' <span class="meta">({len(groups[key])})</span></li>'
            for key, label in sorted(labels.items(), key=lambda kv: kv[1].lower())
        )
        body = (
            f"<h1>{esc(kind.capitalize())}</h1>\n<ul>{items}</ul>"
            if items
            else (f"<h1>{esc(kind.capitalize())}</h1>\n<p>No entries yet.</p>")
        )
    else:
        body = f"<h1>{esc(kind.capitalize())}</h1>\n<p>No entries yet.</p>"
    return page_shell(options, branding, title=kind.capitalize(), body=body, depth=depth)


def browse_group_page(
    options: StaticArchiveOptions,
    branding: Branding,
    *,
    title: str,
    states: list[dict[str, Any]],
) -> bytes:
    body = f"<h1>{esc(title)}</h1>\n{_sermon_entries(states, '../../')}"
    return page_shell(options, branding, title=title, body=body, depth=2)


def year_page(
    options: StaticArchiveOptions,
    branding: Branding,
    *,
    year: str,
    states: list[dict[str, Any]],
) -> bytes:
    body = f"<h1>{esc(year)}</h1>\n{_sermon_entries(states, '../../')}"
    return page_shell(options, branding, title=year, body=body, depth=2)


def search_page(options: StaticArchiveOptions, branding: Branding) -> bytes:
    script = ""
    if branding.search_js_key:
        script = f'<script src="../{esc(branding.search_js_key)}" defer></script>'
    body = (
        "<h1>Search</h1>\n"
        '<label for="search-input">Search sermons</label>\n'
        '<input id="search-input" type="search" autocomplete="off">\n'
        '<ul id="search-results"></ul>\n'
        f"{script}"
    )
    return page_shell(options, branding, title="Search", body=body, depth=1)


def catalog_json(options: StaticArchiveOptions, states: list[dict[str, Any]]) -> bytes:
    sermons = []
    for state in sorted(states, key=lambda s: s.get("slug") or ""):
        meta = state.get("metadata") or {}
        audio = state.get("audio") or {}
        sermons.append(
            {
                "slug": state.get("slug"),
                "url": sermon_url(options, state["canonical_path"]),
                "title": meta.get("title"),
                "preacher": meta.get("preacher"),
                "series": meta.get("series"),
                "occasion": meta.get("occasion"),
                "scripture": list(meta.get("scripture") or []),
                "service_date": state.get("service_date"),
                "duration_ms": audio.get("duration_ms"),
                "audio_url": audio_src(options, audio) if audio else None,
            }
        )
    payload = {"schema": 1, "archive_title": options.archive_title, "sermons": sermons}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def feed_xml(options: StaticArchiveOptions, states: list[dict[str, Any]]) -> bytes:
    title = options.feed_title or options.archive_title
    description = options.feed_description or f"Sermons from {options.church_name}"
    owner = ""
    if options.feed_owner_email:
        owner = (
            f"<itunes:owner><itunes:email>{xml_escape(options.feed_owner_email)}"
            "</itunes:email></itunes:owner>"
        )
    items = []
    ordered = sorted(
        states, key=lambda s: (s.get("service_date") or "", s.get("slug") or ""), reverse=True
    )
    for state in ordered:
        meta = state.get("metadata") or {}
        audio = state.get("audio")
        if not audio:
            continue
        item_title = xml_escape(str(meta.get("title") or "Untitled sermon"))
        link = xml_escape(sermon_url(options, state["canonical_path"]))
        enclosure_url = audio_src(options, audio)
        if not enclosure_url:
            continue
        enclosure = xml_escape(enclosure_url)
        feed_guid = str(state.get("feed_guid") or f"georg-archive:{state['publication_key']}")
        guid_permalink = "true" if feed_guid.startswith(("http://", "https://")) else "false"
        guid = xml_escape(feed_guid)
        pub_date = ""
        if state.get("first_published_at"):
            try:
                from datetime import datetime

                parsed = datetime.fromisoformat(state["first_published_at"])
                pub_date = f"<pubDate>{format_datetime(parsed, usegmt=False)}</pubDate>"
            except ValueError:
                pub_date = ""
        summary = xml_escape(str(state.get("summary") or ""))
        author = ""
        if meta.get("preacher"):
            author = f"<itunes:author>{xml_escape(str(meta['preacher']))}</itunes:author>"
        duration = ""
        if audio.get("duration_ms"):
            seconds = audio["duration_ms"] // 1000
            duration = (
                f"<itunes:duration>{seconds // 3600}:{(seconds % 3600) // 60:02d}:"
                f"{seconds % 60:02d}</itunes:duration>"
            )
        items.append(
            "<item>"
            f"<title>{item_title}</title>"
            f"<link>{link}</link>"
            f'<guid isPermaLink="{guid_permalink}">{guid}</guid>'
            f"{pub_date}"
            f"<description>{summary}</description>"
            f'<enclosure url="{enclosure}" length="{audio["size"]}" '
            f'type="{xml_escape(str(audio["mime"]))}"/>'
            f"{duration}"
            f"{author}"
            "</item>"
        )
    new_feed_url = ""
    if options.feed_migration_mode:
        new_feed_url = (
            f"<itunes:new-feed-url>{xml_escape(options.base)}/feed.xml</itunes:new-feed-url>\n"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
        'xmlns:atom="http://www.w3.org/2005/Atom">\n<channel>\n'
        f"<title>{xml_escape(title)}</title>\n"
        f"<link>{xml_escape(options.base)}</link>\n"
        f'<atom:link href="{xml_escape(options.base)}/feed.xml" rel="self" '
        'type="application/rss+xml"/>\n'
        f"<description>{xml_escape(description)}</description>\n"
        f"<language>{xml_escape(options.feed_language)}</language>\n"
        f"{new_feed_url}"
        f"{owner}\n" + "\n".join(items) + "\n</channel>\n</rss>\n"
    )
    return xml.encode()


def sitemap_xml(options: StaticArchiveOptions, urls: list[str]) -> bytes:
    entries = "".join(f"<url><loc>{xml_escape(url)}</loc></url>" for url in sorted(urls))
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{entries}</urlset>\n"
    )
    return xml.encode()


def robots_txt() -> bytes:
    return b"User-agent: *\nDisallow: /_meta/\n"


_MD_LINK_TEXT = re.compile(r"\[([^\]]+)\]\([^)\s]+\)")


def plain_text(markdown: str) -> str:
    """Transcript Markdown reduced to plain paragraphs (links become their labels)."""
    text = _MD_LINK_TEXT.sub(r"\1", markdown)
    text = re.sub(r"[*_#`]+", "", text)
    paragraphs = [" ".join(block.split()) for block in re.split(r"\n\s*\n", text.strip())]
    return "\n\n".join(p for p in paragraphs if p)


def latest_json(options: StaticArchiveOptions, states: list[dict[str, Any]]) -> bytes:
    """`latest.json`: the single newest published sermon for embedding widgets."""
    ordered = sorted(
        states,
        key=lambda s: (s.get("service_date") or "", s.get("publication_key") or ""),
        reverse=True,
    )
    sermon: dict[str, Any] | None = None
    if ordered:
        state = ordered[0]
        meta = state.get("metadata") or {}
        audio = state.get("audio") or {}
        sermon = {
            "publication_key": state.get("publication_key"),
            "slug": state.get("slug"),
            "title": meta.get("title"),
            "date": state.get("service_date"),
            "preacher": meta.get("preacher"),
            "series": meta.get("series"),
            "scripture": list(meta.get("scripture") or []),
            "summary": state.get("summary"),
            "description": state.get("summary"),
            "audio_url": audio_src(options, audio) if audio else None,
            "audio_bytes": audio.get("size"),
            "duration_seconds": (
                round(audio["duration_ms"] / 1000) if audio.get("duration_ms") else None
            ),
            "transcript": (
                plain_text(state["transcript_markdown"])
                if state.get("transcript_markdown")
                else None
            ),
            "sermon_url": sermon_url(options, state["canonical_path"]),
        }
    payload = {"schema": 1, "sermon": sermon, "archive_url": options.base}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
