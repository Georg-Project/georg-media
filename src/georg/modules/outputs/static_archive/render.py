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
from datetime import date, timedelta
from email.utils import format_datetime
from typing import Any
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape as xml_escape

from georg.modules.outputs.static_archive.occasions import (
    canonical_occasion_group,
    occasion_browse_groups,
    sectioned_occasion_keys,
)
from georg.modules.outputs.static_archive.options import StaticArchiveOptions
from georg.modules.outputs.static_archive.scripture import (
    encoded_ranges,
    split_scripture_references,
)
from georg.modules.outputs.static_archive.scripture_text import (
    ScripturePassage,
    lookup_passages,
    lookup_reference,
)

_SAFE_SCHEMES = frozenset({"https", "http", "mailto"})
_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_MD_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_MD_ITALIC = re.compile(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])")
_HEADING = re.compile(r"^(#{1,4})\s+(.*)$")
_SLUG_UNSAFE = re.compile(r"[^a-z0-9]+")
_MACHINE_NOTICE = re.compile(
    r"^\s*\[(?:machine|automated|automatic)[^\]\n]*"
    r"(?:transcription|translation|transcript|transcribed|translated)[^\]\n]*\]\s*",
    re.IGNORECASE,
)
_WORD = re.compile(r"[\w]+", re.UNICODE)


def slugify(text: str, max_length: int = 60) -> str:
    slug = _SLUG_UNSAFE.sub("-", text.lower()).strip("-")
    return slug[:max_length].rstrip("-") or "sermon"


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
    apple_touch_icon_key: str | None = None
    apple_touch_icon_mime: str = "image/png"
    show_topics: bool = False
    activity_js_key: str | None = None
    """Fixed key of the playback-activity tracker, present only when the archive
    configures a privacy-first analytics provider."""


@dataclass(frozen=True)
class BrowseAxis:
    """Allocated browse groups for one axis."""

    groups: dict[str, list[dict[str, Any]]]
    labels: dict[str, str]
    ordered_keys: tuple[str, ...]


@dataclass(frozen=True)
class RenderContext:
    """Canonical browse slugs shared by every page in one generation."""

    preacher_slugs: dict[str, str]
    preacher_labels: dict[str, str]
    occasion_slugs: dict[str, str]
    topic_slugs: dict[str, str]
    year_grouping: str
    show_topics: bool


@dataclass(frozen=True)
class BrowseData:
    preachers: BrowseAxis
    occasions: BrowseAxis
    years: BrowseAxis
    topics: BrowseAxis
    context: RenderContext
    occasion_redirects: dict[str, str]


def esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def allocate_group_slugs(
    base_slugs: dict[str, str], by_label: dict[str, list[dict[str, Any]]]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """Deterministic collision-free slugs for browse groups."""
    taken: set[str] = set()
    groups: dict[str, list[dict[str, Any]]] = {}
    labels: dict[str, str] = {}
    for label in sorted(by_label):
        slug = base_slugs[label]
        if slug in taken:
            slug = f"{slug}-{short_hash(label, 6)}"
        taken.add(slug)
        groups[slug] = by_label[label]
        labels[slug] = label
    return groups, labels


def effective_occasion(meta: dict[str, Any]) -> str | None:
    occasion = str(meta.get("occasion") or "").strip()
    if occasion:
        return occasion
    series = str(meta.get("series") or "").strip()
    return series or None


def _comparison_form(text: str, *, tolerate_prepositions: bool = False) -> str:
    tokens = [token.lower() for token in _WORD.findall(normalize_text(text))]
    if tolerate_prepositions:
        tokens = ["of" if token in {"in", "on"} else token for token in tokens]
    return " ".join(tokens)


def redundant_title(title: str | None, *occasions: str | None) -> bool:
    """Whether `title` is only the occasion or a legacy auto-generated sermon title."""
    if title is None or not title.strip():
        return False
    exact_title = _comparison_form(title)
    if not exact_title:
        return False
    tolerant_title = _comparison_form(title, tolerate_prepositions=True)
    for occasion in occasions:
        if occasion is None or not occasion.strip():
            continue
        exact_occasion = _comparison_form(occasion)
        if exact_occasion and exact_title == exact_occasion:
            return True
        occasion_form = _comparison_form(occasion, tolerate_prepositions=True)
        if not occasion_form:
            continue
        generated = tolerant_title
        generated_form = False
        if generated.startswith("sermon "):
            generated = generated[len("sermon ") :]
            generated_form = True
        for prefix in ("for ", "on ", "of "):
            if generated.startswith(prefix):
                generated = generated[len(prefix) :]
                generated_form = True
                break
        if generated_form and generated == occasion_form:
            return True
    return False


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalized_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Public metadata normalized for blank/redundant titles and topic lists.

    Legacy `series` remains intact for compatibility; rendering treats it as the
    occasion only when no explicit occasion exists.
    """
    meta = dict(metadata)
    for field in ("title", "preacher", "series", "occasion"):
        meta[field] = _clean_optional_text(meta.get(field))
    if redundant_title(meta.get("title"), meta.get("occasion"), meta.get("series")):
        meta["title"] = None
    raw_topics = meta.get("topics") or ()
    topics: list[str] = []
    if isinstance(raw_topics, str):
        raw_topics = (raw_topics,)
    if isinstance(raw_topics, (list, tuple)):
        for value in raw_topics:
            topic = _clean_optional_text(value)
            if topic and topic not in topics:
                topics.append(topic)
    meta["topics"] = topics
    meta["scripture"] = split_scripture_references(meta.get("scripture"))
    return meta


def normalize_state(state: dict[str, Any]) -> dict[str, Any]:
    """A shallow state copy with normalized public metadata."""
    normalized = dict(state)
    normalized["metadata"] = normalized_metadata(dict(state.get("metadata") or {}))
    return normalized


def _title_parts(text: str) -> tuple[list[str], str]:
    """Split leading ecclesiastical titles from a person name."""
    value = " ".join(text.split())
    value = re.sub(
        r",\s*(?:(?:senior|associate|assistant|lead)\s+)?"
        r"(?:pastor|vicar|deaconess|deacon|chaplain|bishop|president|professor)\b[^,]*$",
        "",
        value,
        flags=re.IGNORECASE,
    ).strip()
    alternatives = (
        ("rev. dr.", "Rev. Dr."),
        ("rev.", "Rev."),
        ("pastor", "Pastor"),
        ("pr.", "Pr."),
        ("vicar", "Vicar"),
        ("seminarian", "Seminarian"),
        ("dr.", "Dr."),
        ("deaconess", "Deaconess"),
        ("deacon", "Deacon"),
        ("chaplain", "Chaplain"),
        ("bishop", "Bishop"),
        ("president", "President"),
        ("prof.", "Prof."),
    )
    titles: list[str] = []
    rest = value
    while rest:
        lowered = rest.lower()
        matched = False
        for prefix, canonical in alternatives:
            if lowered.startswith(prefix + " "):
                titles.append(canonical)
                rest = rest[len(prefix) + 1 :].strip()
                matched = True
                break
        if not matched:
            break
    return titles, rest or value


def split_preacher_name(preacher: str) -> tuple[list[str], str]:
    """Canonical ecclesiastical titles and bare person-name part."""
    return _title_parts(preacher)


def canonical_person_key(preacher: str) -> str:
    """Stable case/decorator-insensitive key used to merge one person's titles."""
    _titles, bare = split_preacher_name(preacher)
    tokens = [token.lower() for token in _WORD.findall(normalize_text(bare))]
    return " ".join(tokens) or normalize_text(preacher).strip()


def _date_order(value: object) -> int:
    try:
        return date.fromisoformat(str(value)).toordinal()
    except ValueError:
        return 0


def _latest_order(states: list[dict[str, Any]]) -> int:
    return max((_date_order(state.get("service_date")) for state in states), default=0)


def _ordered_browse_axis(
    groups: dict[str, list[dict[str, Any]]],
    labels: dict[str, str],
    *,
    mode: str,
    sort_names: dict[str, str] | None = None,
) -> BrowseAxis:
    keys = tuple(groups)
    if mode == "count_recent_name":
        ordered = sorted(
            keys,
            key=lambda key: (
                -len(groups[key]),
                -_latest_order(groups[key]),
                (sort_names or {}).get(key, labels[key]).lower(),
                (sort_names or {}).get(key, labels[key]),
                labels[key].lower(),
                labels[key],
            ),
        )
    elif mode == "count_name":
        ordered = sorted(
            keys, key=lambda key: (-len(groups[key]), labels[key].lower(), labels[key])
        )
    elif mode == "year":
        ordered = sorted(keys, key=lambda key: (-int(key[:4] or 0), key))
    else:
        ordered = sorted(keys, key=lambda key: (labels[key].lower(), labels[key]))
    return BrowseAxis(groups=groups, labels=labels, ordered_keys=tuple(ordered))


def build_browse_data(states: list[dict[str, Any]], options: StaticArchiveOptions) -> BrowseData:
    """Canonical merged browse data shared by shell pages, listings, catalog, and search."""
    normalized_states = [normalize_state(state) for state in states]

    person_buckets: dict[str, dict[str, Any]] = {}
    for state in normalized_states:
        meta = state.get("metadata") or {}
        raw = meta.get("preacher")
        if not raw:
            continue
        canonical = canonical_person_key(str(raw))
        bucket = person_buckets.setdefault(
            canonical,
            {"states": [], "raws": set(), "titles": {}, "bare_names": set()},
        )
        bucket["states"].append(state)
        bucket["raws"].add(str(raw))
        titles, bare = split_preacher_name(str(raw))
        if bare:
            bucket["bare_names"].add(bare)
        for title in titles:
            current = bucket["titles"].get(title, 0)
            bucket["titles"][title] = max(current, _date_order(state.get("service_date")))

    person_by_label: dict[str, list[dict[str, Any]]] = {}
    person_base_slugs: dict[str, str] = {}
    person_info: dict[str, tuple[str, str]] = {}
    for canonical in sorted(person_buckets):
        bucket = person_buckets[canonical]
        bare_names = sorted(bucket["bare_names"], key=lambda name: (str(name).lower(), str(name)))
        bare = str(bare_names[0]).strip() if bare_names else canonical.title()
        titles = sorted(
            bucket["titles"],
            key=lambda title: (-int(bucket["titles"][title]), title),
        )
        display = f"{'/'.join(titles)} {bare}" if titles else bare
        person_by_label[display] = list(bucket["states"])
        person_base_slugs[display] = slugify(canonical or bare)
        person_info[canonical] = (display, canonical)
    preacher_groups, preacher_labels = allocate_group_slugs(person_base_slugs, person_by_label)
    preacher_slugs: dict[str, str] = {}
    preacher_display_by_slug: dict[str, str] = {}
    preacher_sort_names: dict[str, str] = {}
    label_to_slug = {label: slug for slug, label in preacher_labels.items()}
    for canonical, (display, _bare_key) in person_info.items():
        slug = label_to_slug[display]
        preacher_display_by_slug[slug] = display
        preacher_sort_names[slug] = canonical
        for raw in person_buckets[canonical]["raws"]:
            preacher_slugs[str(raw)] = slug
    preachers = _ordered_browse_axis(
        preacher_groups,
        preacher_labels,
        mode="count_recent_name",
        sort_names=preacher_sort_names,
    )

    occasions_by_label: dict[str, list[dict[str, Any]]] = {}
    raw_occasions_by_label: dict[str, list[dict[str, Any]]] = {}
    occasion_group_by_raw: dict[str, str] = {}
    topics_by_label: dict[str, list[dict[str, Any]]] = {}
    year_groups: dict[str, list[dict[str, Any]]] = {}
    for state in normalized_states:
        meta = state.get("metadata") or {}
        occasion = effective_occasion(meta)
        if occasion:
            groups = occasion_browse_groups(occasion)
            group_label = groups[0]
            occasion_group_by_raw[occasion] = group_label
            raw_occasions_by_label.setdefault(occasion, []).append(state)
            for label in groups:
                occasions_by_label.setdefault(label, []).append(state)
        for topic in meta.get("topics") or ():
            topics_by_label.setdefault(str(topic), []).append(state)
        key = year_key_for_iso(str(state.get("service_date") or ""), options.year_grouping)
        if key:
            year_groups.setdefault(key, []).append(state)

    occasion_groups, occasion_labels = allocate_group_slugs(
        {label: slugify(label) for label in sorted(occasions_by_label)}, occasions_by_label
    )
    occasion_slug_by_label = {label: slug for slug, label in occasion_labels.items()}
    occasion_slugs = {
        raw: occasion_slug_by_label[group_label]
        for raw, group_label in sorted(occasion_group_by_raw.items())
    }
    _legacy_occasion_groups, legacy_occasion_labels = allocate_group_slugs(
        {label: slugify(label) for label in sorted(raw_occasions_by_label)},
        raw_occasions_by_label,
    )
    legacy_occasion_slug_by_label = {label: slug for slug, label in legacy_occasion_labels.items()}
    occasion_redirects = {
        legacy_occasion_slug_by_label[raw]: occasion_slug_by_label[group_label]
        for raw, group_label in sorted(occasion_group_by_raw.items())
        if legacy_occasion_slug_by_label[raw] != occasion_slug_by_label[group_label]
        and legacy_occasion_slug_by_label[raw] not in occasion_groups
    }
    ordered_occasion_keys = tuple(
        key
        for _heading, section_keys in sectioned_occasion_keys(
            tuple(occasion_groups), occasion_labels
        )
        for key in section_keys
    )
    occasions = BrowseAxis(
        groups=occasion_groups,
        labels=occasion_labels,
        ordered_keys=ordered_occasion_keys,
    )
    topic_groups, topic_labels = allocate_group_slugs(
        {label: slugify(label) for label in sorted(topics_by_label)}, topics_by_label
    )
    topics = _ordered_browse_axis(topic_groups, topic_labels, mode="count_name")
    year_labels = {key: year_label(key, options.year_grouping) for key in sorted(year_groups)}
    years = BrowseAxis(
        groups=year_groups,
        labels=year_labels,
        ordered_keys=tuple(sorted(year_groups, key=lambda key: (-int(key[:4] or 0), key))),
    )

    context = RenderContext(
        preacher_slugs=preacher_slugs,
        preacher_labels=preacher_display_by_slug,
        occasion_slugs=occasion_slugs,
        topic_slugs={label: slug for slug, label in topic_labels.items()},
        year_grouping=options.year_grouping,
        show_topics=bool(topic_groups),
    )
    return BrowseData(
        preachers=preachers,
        occasions=occasions,
        years=years,
        topics=topics,
        context=context,
        occasion_redirects=occasion_redirects,
    )


def advent_one(year: int) -> date:
    """First Sunday in Advent: the Sunday between November 27 and December 3."""
    november_27 = date(year, 11, 27)
    return november_27 + timedelta(days=(6 - november_27.weekday()) % 7)


def church_year_for(day: date) -> str:
    """Church year `YYYY-YYYY` beginning on the First Sunday in Advent."""
    if day >= advent_one(day.year):
        return f"{day.year}-{day.year + 1}"
    return f"{day.year - 1}-{day.year}"


def year_key_for_iso(value: str, grouping: str) -> str | None:
    if len(value) < 4 or not value[:4].isdigit():
        return None
    if grouping == "calendar":
        return value[:4]
    try:
        day = date.fromisoformat(value[:10])
    except ValueError:
        return value[:4]
    return church_year_for(day)


def year_label(key: str, grouping: str) -> str:
    if grouping == "church":
        match = re.fullmatch(r"(\d{4})-(\d{4})", key)
        if match:
            end = int(match.group(2))
            return f"{match.group(1)}\u2013{end % 100:02d}"
    return key


def page_shell(
    options: StaticArchiveOptions,
    branding: Branding,
    *,
    title: str,
    body: str,
    depth: int = 0,
    noindex: bool = False,
    head_extra: str = "",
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
            f"← Back to {esc(options.church_name)}</a>"
        )
    favicon = ""
    if branding.favicon_key:
        favicon = (
            f'<link rel="icon" type="{esc(branding.favicon_mime)}" '
            f'href="{root}{esc(branding.favicon_key)}">'
        )
    apple_touch_icon = ""
    if branding.apple_touch_icon_key:
        apple_touch_icon = (
            f'<link rel="apple-touch-icon" type="{esc(branding.apple_touch_icon_mime)}" '
            f'href="{root}{esc(branding.apple_touch_icon_key)}">'
        )
    robots = '<meta name="robots" content="noindex">\n' if noindex else ""
    home_href = root or "./"
    topics_nav = f'<a href="{root}topics/">Topics</a>' if branding.show_topics else ""
    nav = (
        f'<nav class="site-nav">'
        f'<a href="{home_href}">Sermons</a>'
        f'<a href="{root}preachers/">Preachers</a>'
        f'<a href="{root}occasions/">Occasions</a>'
        f'<a href="{root}years/">Years</a>'
        f"{topics_nav}"
        f'<a href="{root}search/">Search</a>'
        f"</nav>"
    )
    header_branding = ""
    if logo or church_link:
        header_branding = f'<div class="header-branding">{logo}{church_link}</div>'
    script = ""
    if branding.search_js_key:
        script = f'<script src="{root}{esc(branding.search_js_key)}" defer></script>'
    analytics_scripts = ""
    if branding.activity_js_key:
        from georg.modules.outputs.static_archive.embed import (
            provider_script_attributes,
            provider_script_url,
        )

        provider_url = provider_script_url(options)
        if provider_url and safe_href(provider_url):
            attrs = "".join(
                f' {esc(name)}="{esc(value)}"'
                for name, value in sorted(provider_script_attributes(options).items())
            )
            analytics_scripts += f'<script src="{esc(provider_url)}"{attrs} defer></script>\n'
        analytics_scripts += f'<script src="{root}{esc(branding.activity_js_key)}" defer></script>'
    document = f"""<!DOCTYPE html>
<html lang="{esc(options.feed_language)}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{robots}{head_extra}<title>{esc(title)} — {esc(options.archive_title)}</title>
<link rel="stylesheet" href="{root}{esc(branding.theme_css_key)}">
{favicon}
{apple_touch_icon}
{script}
{analytics_scripts}
</head>
<body>
<header class="site-header">
{header_branding}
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


def redirect_page(
    options: StaticArchiveOptions,
    branding: Branding,
    *,
    title: str,
    target_href: str,
    depth: int,
) -> bytes:
    """A noindex static redirect page for a renamed browse group."""
    href = esc(target_href)
    body = (
        f"<h1>{esc(title)}</h1>"
        f'<p>This occasion page has moved to <a href="{href}">{esc(title)}</a>.</p>'
    )
    return page_shell(
        options,
        branding,
        title=f"Redirecting to {title}",
        body=body,
        depth=depth,
        noindex=True,
        head_extra=f'<meta http-equiv="refresh" content="0; url={href}">\n',
    )


def sermon_url(options: StaticArchiveOptions, canonical_path: str) -> str:
    return f"{options.base}/{canonical_path}"


def audio_url(options: StaticArchiveOptions, audio_key: str) -> str:
    return f"{options.base}/{audio_key}"


def browse_url(options: StaticArchiveOptions, kind: str, key: str) -> str:
    return f"{options.base}/{kind}/{key}/"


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


def bulletin_href(options: StaticArchiveOptions, state: dict[str, Any]) -> str | None:
    """Public URL of a state's bulletin PDF, derived from its key like audio URLs.

    Returns None unless the archive opts in with `include_bulletin_pdf`, so
    disabling the option hides existing links, and the URL follows the current
    base URL rather than the address captured at publish time.
    """
    if not options.include_bulletin_pdf:
        return None
    bulletin = state.get("bulletin_pdf")
    if not isinstance(bulletin, dict):
        return None
    key = bulletin.get("key")
    if key:
        return audio_url(options, str(key))
    url = bulletin.get("url")
    href = safe_href(str(url)) if url else None
    return href


def video_href(options: StaticArchiveOptions, state: dict[str, Any]) -> str | None:
    """Public URL of a state's permanent sermon video, gated by the video option."""
    if not options.include_sermon_video:
        return None
    video = state.get("video")
    if not isinstance(video, dict):
        return None
    key = video.get("key")
    return audio_url(options, str(key)) if key else None


def video_payload(options: StaticArchiveOptions, state: dict[str, Any]) -> dict[str, Any] | None:
    """Public video metadata for machine-readable archive documents."""
    url = video_href(options, state)
    video = state.get("video")
    if url is None or not isinstance(video, dict):
        return None
    return {
        "url": url,
        "sha256": video.get("sha256"),
        "size_bytes": video.get("size_bytes"),
        "mime": video.get("mime") or "video/mp4",
    }


def _audio_duration_seconds(audio: object) -> int | None:
    if not isinstance(audio, dict):
        return None
    duration_ms = audio.get("duration_ms")
    if not isinstance(duration_ms, int) or isinstance(duration_ms, bool) or duration_ms < 0:
        return None
    return round(duration_ms / 1000)


def _phone_audio_entry(
    options: StaticArchiveOptions, audio: object
) -> tuple[str | None, int | None, list[str]]:
    if not isinstance(audio, dict):
        return None, None, []
    first_url = audio_src(options, audio)
    duration = _audio_duration_seconds(audio)
    chunks = audio.get("chunks")
    if chunks is not None:
        if not isinstance(chunks, list):
            return None, duration, []
        urls = []
        for chunk in chunks:
            if not isinstance(chunk, dict):
                return None, duration, []
            url = audio_src(options, chunk)
            if url is None:
                return None, duration, []
            urls.append(url)
        return (urls[0] if urls else None), duration, urls
    urls = [first_url] if first_url is not None else []
    return first_url, duration, urls


def _phone_pcm_url(options: StaticArchiveOptions, audio: object) -> str | None:
    if not isinstance(audio, dict):
        return None
    pcm = audio.get("pcm")
    if not isinstance(pcm, dict):
        return None
    return audio_src(options, pcm)


def phone_manifest_json(options: StaticArchiveOptions, states: list[dict[str, Any]]) -> bytes:
    """Deterministic Dial-a-Sermon manifest shared with the stateless phone webhook.

    `generated_at` is derived only from included publication states, never from the
    build clock, so rebuilding an unchanged archive produces byte-identical JSON.
    """
    published = [normalize_state(state) for state in states if state.get("state") == "published"]
    sermon_dates = {
        str(state.get("service_date"))
        for state in published
        if state.get("service_date") and not state.get("phone_service_only")
    }
    service_only_audio: dict[str, list[object]] = {}
    for state in published:
        if not state.get("phone_service_only") or not state.get("service_date"):
            continue
        phone_audio = state.get("phone_audio")
        if isinstance(phone_audio, dict):
            service_only_audio.setdefault(str(state["service_date"]), []).append(
                phone_audio.get("service")
            )

    rows: list[tuple[dict[str, Any], str]] = []
    for state in published:
        service_date = state.get("service_date")
        service_date_text = str(service_date) if service_date else ""
        if state.get("phone_service_only") and service_date_text in sermon_dates:
            continue
        meta = state["metadata"]
        phone_audio = state.get("phone_audio")
        if not isinstance(phone_audio, dict):
            phone_audio = {}

        sermon_url, sermon_duration, sermon_urls = _phone_audio_entry(
            options, phone_audio.get("sermon")
        )
        if sermon_url is None:
            sermon_url, sermon_duration, sermon_urls = _phone_audio_entry(
                options, state.get("audio")
            )
        service_audio = phone_audio.get("service")
        service_url, service_duration, service_urls = _phone_audio_entry(options, service_audio)
        if service_url is None and not state.get("phone_service_only"):
            for legacy_service in service_only_audio.get(service_date_text, []):
                service_url, service_duration, service_urls = _phone_audio_entry(
                    options, legacy_service
                )
                if service_url is not None:
                    service_audio = legacy_service
                    break
        if sermon_url is None and service_url is None:
            continue

        identifier = state.get("slug") or service_date or state.get("publication_key") or ""
        item = {
            "id": str(identifier),
            "date": str(service_date) if service_date else None,
            "title": meta.get("title"),
            "occasion": effective_occasion(meta),
            "preacher": meta.get("preacher"),
            "sermon_audio_url": sermon_url,
            "sermon_audio_urls": sermon_urls,
            "sermon_duration_s": sermon_duration if sermon_url else None,
            "service_audio_url": service_url,
            "service_audio_urls": service_urls,
            "service_duration_s": service_duration if service_url else None,
        }
        if options.phone_stream_pcm:
            sermon_pcm_url = (
                _phone_pcm_url(options, phone_audio.get("sermon")) if sermon_url else None
            )
            service_pcm_url = _phone_pcm_url(options, service_audio) if service_url else None
            if sermon_pcm_url is not None:
                item["sermon_pcm_url"] = sermon_pcm_url
            if service_pcm_url is not None:
                item["service_pcm_url"] = service_pcm_url
        rows.append((item, str(state.get("updated_at") or "")))

    rows.sort(
        key=lambda row: (str(row[0].get("date") or ""), str(row[0].get("id") or "")),
        reverse=True,
    )
    if options.phone_limit > 0:
        rows = rows[: options.phone_limit]
    items = [item for item, _updated_at in rows]
    payload = {
        "schema": 1,
        "church_name": options.church_name,
        "generated_at": max((updated_at for _item, updated_at in rows), default=""),
        "greeting_audio_url": options.phone_greeting_url,
        "items": items,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _formatted_date(value: str) -> str:
    try:
        day = date.fromisoformat(value[:10])
    except ValueError:
        return value
    return f"{day.strftime('%B')} {day.day}, {day.year}"


def display_title(state: dict[str, Any]) -> tuple[str, bool]:
    """Public heading plus a legacy boolean retained for internal callers.

    Missing and redundant titles become descriptive generated headings. Occasion
    metadata is never consumed by the heading: it remains a separate browsable facet.
    The boolean is always false because generated headings no longer suppress metadata.
    """
    meta = normalized_metadata(dict(state.get("metadata") or {}))
    title = meta.get("title")
    occasion = effective_occasion(meta)
    if title and not redundant_title(title, occasion, meta.get("series")):
        return str(title), False
    if occasion:
        return f"Sermon for {occasion}", False
    scripture = meta.get("scripture") or []
    if scripture:
        return f"Sermon for {scripture[0]}", False
    if state.get("service_date"):
        return f"Sermon on {_formatted_date(str(state['service_date']))}", False
    return "Sermon", False


def _metadata_href(root: str, kind: str, key: str) -> str:
    return f"{root}{kind}/{key}/"


def _context_for_state(
    state: dict[str, Any], options: StaticArchiveOptions, context: RenderContext | None
) -> RenderContext:
    if context is not None:
        return context
    return build_browse_data([state], options).context


def _preacher_link(raw: object, root: str, context: RenderContext) -> str:
    value = str(raw)
    slug = context.preacher_slugs.get(value) or slugify(canonical_person_key(value))
    label = context.preacher_labels.get(slug, value)
    return f'<a href="{esc(_metadata_href(root, "preachers", slug))}">{esc(label)}</a>'


def _occasion_link(value: object, root: str, context: RenderContext) -> str:
    label = str(value)
    slug = context.occasion_slugs.get(label) or slugify(canonical_occasion_group(label))
    return f'<a href="{esc(_metadata_href(root, "occasions", slug))}">{esc(label)}</a>'


def scripture_search_href(root: str, reference: str) -> str:
    return f"{root}search/#q={quote(reference, safe='')}"


def _scripture_link(value: object, root: str) -> str:
    label = str(value)
    return f'<a href="{esc(scripture_search_href(root, label))}">{esc(label)}</a>'


def _topic_link(value: object, root: str, context: RenderContext) -> str:
    label = str(value)
    slug = context.topic_slugs.get(label) or slugify(label)
    href = esc(_metadata_href(root, "topics", slug))
    return f'<a class="topic-chip" href="{href}">{esc(label)}</a>'


def _date_link(value: object, root: str, context: RenderContext) -> str:
    text = str(value)
    key = year_key_for_iso(text, context.year_grouping)
    if key:
        return f'<a href="{esc(_metadata_href(root, "years", key))}">{esc(text)}</a>'
    return esc(text)


def _scripture_passage_details(passage: ScripturePassage, *, root: str | None = None) -> str:
    verse_html = "".join(
        f'<sup class="verse-num">{verse.verse}</sup>{esc(verse.text)} ' for verse in passage.verses
    ).rstrip()
    more_link = ""
    if root is not None:
        href = esc(scripture_search_href(root, passage.reference))
        more_link = (
            f' <a class="scripture-more" href="{href}" '
            f'aria-label="More sermons on {esc(passage.reference)}">More sermons</a>'
        )
    return (
        "<details>\n"
        f"<summary>{esc(passage.reference)} "
        f'<span class="muted">(WEB)</span>{more_link}</summary>\n'
        f'<p class="verses">{verse_html}</p>\n'
        '<p class="scripture-attribution">World English Bible (Public Domain)</p>\n'
        "</details>"
    )


def scripture_readings_html(passages: list[ScripturePassage]) -> str:
    """Collapsible WEB reading blocks for the sermon detail page."""
    if not passages:
        return ""
    inner = "\n".join(_scripture_passage_details(passage) for passage in passages)
    return f'<section class="scripture-readings">\n{inner}\n</section>'


def _sermon_scripture_section(references: list[str], *, root: str, scripture_text: str) -> str:
    """Unified Scripture section: collapsible WEB readings with inline search links,
    falling back to plain search links when WEB text is disabled or unavailable."""
    if not references:
        return ""
    if scripture_text == "web":
        resolved = [(ref, lookup_reference(ref)) for ref in references]
        if any(passage is not None for _, passage in resolved):
            items: list[str] = []
            for ref, passage in resolved:
                if passage is not None:
                    items.append(_scripture_passage_details(passage, root=root))
                else:
                    items.append(f'<p class="scripture-link-only">{_scripture_link(ref, root)}</p>')
            inner = "\n".join(items)
            return f'<section class="scripture-readings">\n<h3>Scripture</h3>\n{inner}\n</section>'
    refs = "".join(f"<li>{_scripture_link(ref, root)}</li>" for ref in references)
    return f"<h3>Scripture</h3>\n<ul>{refs}</ul>"


def sermon_page(
    options: StaticArchiveOptions,
    branding: Branding,
    state: dict[str, Any],
    context: RenderContext | None = None,
) -> bytes:
    state = normalize_state(state)
    meta = state["metadata"]
    title, _generated_heading = display_title(state)
    context = _context_for_state(state, options, context)
    root = "../../../"
    details: list[str] = []
    if state.get("service_date"):
        details.append(_date_link(state["service_date"], root, context))
    if meta.get("preacher"):
        details.append(_preacher_link(meta["preacher"], root, context))
    occasion = effective_occasion(meta)
    if occasion:
        details.append(_occasion_link(occasion, root, context))
    meta_line = f'<p class="meta">{" · ".join(details)}</p>' if details else ""
    scripture = _sermon_scripture_section(
        list(meta.get("scripture") or []),
        root=root,
        scripture_text=options.scripture_text,
    )
    topics = ""
    if meta.get("topics"):
        chips = "".join(_topic_link(topic, root, context) for topic in meta["topics"])
        topics = f'<p class="topic-chips">{chips}</p>'
    tracking_attrs = (
        f' data-georg-sermon-key="{esc(state.get("publication_key") or "")}"'
        f' data-georg-sermon-title="{esc(title)}"'
        f' data-georg-sermon-date="{esc(state.get("service_date") or "")}"'
        ' data-georg-source="archive"'
    )
    video_player = ""
    video_src = video_href(options, state)
    if video_src:
        video_player = (
            f'<video class="video-player" controls preload="metadata" playsinline '
            f'src="{esc(video_src)}"{tracking_attrs}></video>'
        )
    audio = state.get("audio")
    player = ""
    if audio:
        src = audio_src(options, audio)
        if src:
            player = (
                f'<audio class="audio-player" controls preload="metadata" src="{esc(src)}"'
                f"{tracking_attrs}></audio>"
            )
        if audio.get("duration_ms"):
            minutes = round(audio["duration_ms"] / 60000)
            player += f'\n<p class="meta">{minutes} min</p>'
    bulletin_link = ""
    href = bulletin_href(options, state)
    if href:
        bulletin_link = (
            '<p class="sermon-actions">'
            f'<a class="bulletin-link" href="{esc(href)}" '
            'type="application/pdf">Download Bulletin (PDF)</a></p>'
        )
    summary = ""
    if state.get("summary"):
        summary = f"<p>{esc(state['summary'])}</p>"
    transcript = ""
    if state.get("transcript_markdown"):
        rendered = markdown_html(state["transcript_markdown"])
        transcript = f'<section class="transcript"><h2>Transcript</h2>\n{rendered}</section>'
    body = (
        f"<article>\n<h1>{esc(title)}</h1>\n{meta_line}\n{topics}\n{summary}\n{scripture}\n"
        f"{video_player}\n{player}\n{bulletin_link}\n{transcript}\n</article>"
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


def strip_machine_notice(text: str) -> str:
    previous = None
    cleaned = text
    while previous != cleaned:
        previous = cleaned
        cleaned = _MACHINE_NOTICE.sub("", cleaned, count=1)
    return cleaned


_MD_LINK_TEXT = re.compile(r"\[([^\]]+)\]\([^)\s]+\)")


def plain_text(markdown: str) -> str:
    """Transcript Markdown reduced to plain paragraphs (links become their labels)."""
    text = _MD_LINK_TEXT.sub(r"\1", markdown)
    text = re.sub(r"[*_#`]+", "", text)
    paragraphs = [" ".join(block.split()) for block in re.split(r"\n\s*\n", text.strip())]
    return "\n\n".join(p for p in paragraphs if p)


def teaser_text(state: dict[str, Any], length: int = 180) -> str:
    """Plain-text teaser of summary or transcript, without machine-transcript notices."""
    source = state.get("summary") or state.get("transcript_markdown") or ""
    text = plain_text(strip_machine_notice(str(source)))
    text = " ".join(text.split())
    if len(text) <= length:
        return text
    cut = text[:length].rstrip()
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" .,;:") + "…"


def _play_button(options: StaticArchiveOptions, state: dict[str, Any], title: str) -> str:
    audio = state.get("audio")
    src = audio_src(options, audio) if audio else None
    if not src:
        return '<span class="play-button-spacer" aria-hidden="true"></span>'
    tracking = (
        f' data-georg-sermon-key="{esc(state.get("publication_key") or "")}"'
        f' data-georg-sermon-title="{esc(title)}"'
        f' data-georg-sermon-date="{esc(state.get("service_date") or "")}"'
        ' data-georg-source="archive"'
    )
    return (
        f'<button type="button" class="play-button" data-audio-src="{esc(src)}"{tracking} '
        f'aria-label="Play {esc(title)}">Play</button>'
    )


def sermon_entry_html(
    options: StaticArchiveOptions,
    state: dict[str, Any],
    root: str,
    context: RenderContext | None = None,
) -> str:
    """One dense, linked sermon row shared by home, browse pages, and search parity."""
    state = normalize_state(state)
    meta = state["metadata"]
    context = _context_for_state(state, options, context)
    title, _generated_heading = display_title(state)
    href = f"{root}{state['canonical_path']}"
    details: list[str] = []
    if state.get("service_date"):
        details.append(_date_link(state["service_date"], root, context))
    if meta.get("preacher"):
        details.append(_preacher_link(meta["preacher"], root, context))
    occasion = effective_occasion(meta)
    if occasion:
        details.append(_occasion_link(occasion, root, context))
    if meta.get("scripture"):
        details.extend(_scripture_link(ref, root) for ref in meta["scripture"])
    details_html = f'<p class="meta entry-meta">{" · ".join(details)}</p>' if details else ""
    teaser = teaser_text(state)
    teaser_html = f'<p class="teaser">{esc(teaser)}</p>' if teaser else ""
    topics_html = ""
    if meta.get("topics"):
        topics_html = (
            '<p class="topic-chips">'
            + "".join(_topic_link(topic, root, context) for topic in meta["topics"])
            + "</p>"
        )
    return (
        '<li class="sermon-entry">'
        '<div class="entry-main">'
        f"{_play_button(options, state, title)}"
        '<div class="entry-text">'
        f'<h2 class="entry-title"><a href="{esc(href)}">{esc(title)}</a></h2>'
        f"{details_html}{teaser_html}{topics_html}"
        "</div></div></li>"
    )


def _sermon_entries(
    states: list[dict[str, Any]],
    root: str,
    options: StaticArchiveOptions | None = None,
    context: RenderContext | None = None,
) -> str:
    items = []
    ordered = sorted(
        states, key=lambda s: (s.get("service_date") or "", s.get("slug") or ""), reverse=True
    )
    if options is not None and context is None:
        context = build_browse_data(ordered, options).context
    for state in ordered:
        if options is None:
            # Backward-compatible minimal rendering for direct internal callers.
            meta = state.get("metadata") or {}
            title = meta.get("title") or "Untitled sermon"
            bits = [b for b in (state.get("service_date"), meta.get("preacher")) if b]
            detail = f' <span class="meta">{esc(" · ".join(bits))}</span>' if bits else ""
            href = f"{root}{esc(state['canonical_path'])}"
            items.append(f'<li><a href="{href}">{esc(title)}</a>{detail}</li>')
        else:
            items.append(sermon_entry_html(options, state, root, context))
    return f'<ul class="sermon-list">{"".join(items)}</ul>' if items else "<p>No sermons yet.</p>"


def home_page(
    options: StaticArchiveOptions,
    branding: Branding,
    states: list[dict[str, Any]],
    context: RenderContext | None = None,
) -> bytes:
    body = f"<h1>{esc(options.archive_title)}</h1>\n{_sermon_entries(states, '', options, context)}"
    return page_shell(options, branding, title=options.archive_title, body=body)


def browse_index_page(
    options: StaticArchiveOptions,
    branding: Branding,
    *,
    kind: str,
    groups: dict[str, list[dict[str, Any]]],
    labels: dict[str, str],
    depth: int,
    heading: str | None = None,
    ordered_keys: tuple[str, ...] | None = None,
) -> bytes:
    """Index of browse groups (e.g. all preachers), or one group's sermons."""
    root = "../" * depth
    title_text = heading or kind.capitalize()
    keys = ordered_keys or tuple(sorted(labels, key=lambda key: (labels[key].lower(), labels[key])))

    def list_items(item_keys: tuple[str, ...]) -> str:
        return "".join(
            f'<li><a href="{root}{kind}/{esc(key)}/">{esc(labels[key])}</a>'
            f' <span class="meta">({len(groups[key])})</span></li>'
            for key in item_keys
            if key in labels
        )

    body = ""
    if kind == "occasions":
        sections = sectioned_occasion_keys(keys, labels)
        if len(sections) > 1:
            content = "".join(
                f"<h2>{esc(heading)}</h2>\n<ul>{list_items(section_keys)}</ul>"
                for heading, section_keys in sections
            )
            body = f"<h1>{esc(title_text)}</h1>\n{content}"
    if not body:
        items = list_items(keys)
        body = (
            f"<h1>{esc(title_text)}</h1>\n<ul>{items}</ul>"
            if items
            else (f"<h1>{esc(title_text)}</h1>\n<p>No entries yet.</p>")
        )
    return page_shell(options, branding, title=title_text, body=body, depth=depth)


def browse_group_page(
    options: StaticArchiveOptions,
    branding: Branding,
    *,
    title: str,
    states: list[dict[str, Any]],
    context: RenderContext | None = None,
) -> bytes:
    body = f"<h1>{esc(title)}</h1>\n{_sermon_entries(states, '../../', options, context)}"
    return page_shell(options, branding, title=title, body=body, depth=2)


def year_page(
    options: StaticArchiveOptions,
    branding: Branding,
    *,
    year: str,
    states: list[dict[str, Any]],
    context: RenderContext | None = None,
) -> bytes:
    body = f"<h1>{esc(year)}</h1>\n{_sermon_entries(states, '../../', options, context)}"
    return page_shell(options, branding, title=year, body=body, depth=2)


def search_page(options: StaticArchiveOptions, branding: Branding) -> bytes:
    body = (
        "<h1>Search</h1>\n"
        '<label for="search-input">Search sermons</label>\n'
        '<input id="search-input" type="search" autocomplete="off" '
        'placeholder="Title, preacher, topic, or Scripture (for example Isaiah 40:5-10)">\n'
        '<p class="meta">Search any words, or a Scripture book, chapter, verse, or range '
        "such as <strong>Isaiah 40:5-10</strong>, <strong>Matthew 11</strong>, or "
        "<strong>Romans</strong>.</p>\n"
        '<ul id="search-results" class="sermon-list"></ul>\n'
    )
    return page_shell(options, branding, title="Search", body=body, depth=1)


def _absolute_browse_url(options: StaticArchiveOptions, kind: str, key: str) -> str:
    return browse_url(options, kind, key)


def catalog_json(
    options: StaticArchiveOptions,
    states: list[dict[str, Any]],
    context: RenderContext | None = None,
) -> bytes:
    browse = build_browse_data(states, options)
    context = context or browse.context
    sermons = []
    for original in sorted(states, key=lambda s: s.get("slug") or ""):
        state = normalize_state(original)
        meta = state["metadata"]
        audio = state.get("audio") or {}
        title, _uses_occasion = display_title(state)
        preacher_url = None
        if meta.get("preacher"):
            preacher_url = _absolute_browse_url(
                options,
                "preachers",
                context.preacher_slugs.get(str(meta["preacher"]))
                or slugify(canonical_person_key(str(meta["preacher"]))),
            )
        occasion = effective_occasion(meta)
        occasion_url = (
            _absolute_browse_url(
                options,
                "occasions",
                context.occasion_slugs.get(occasion) or slugify(canonical_occasion_group(occasion)),
            )
            if occasion
            else None
        )
        year_key = year_key_for_iso(str(state.get("service_date") or ""), context.year_grouping)
        scripture_links = []
        for ref in meta.get("scripture") or ():
            scripture_links.append(
                {
                    "label": str(ref),
                    "url": f"{options.base}/search/#q={quote(str(ref), safe='')}",
                }
            )
        topic_links = []
        for topic in meta.get("topics") or ():
            key = context.topic_slugs.get(str(topic)) or slugify(str(topic))
            topic_links.append(
                {"label": str(topic), "url": _absolute_browse_url(options, "topics", key)}
            )
        sermons.append(
            {
                "slug": state.get("slug"),
                "url": sermon_url(options, state["canonical_path"]),
                "title": meta.get("title"),
                "display_title": title,
                "preacher": meta.get("preacher"),
                "preacher_url": preacher_url,
                "series": meta.get("series"),
                "occasion": occasion,
                "occasion_url": occasion_url,
                "scripture": list(meta.get("scripture") or []),
                "scripture_links": scripture_links,
                "scripture_ranges": encoded_ranges(meta.get("scripture") or []),
                "topics": list(meta.get("topics") or []),
                "topic_links": topic_links,
                "teaser": teaser_text(state),
                "service_date": state.get("service_date"),
                "year_url": (
                    _absolute_browse_url(options, "years", year_key) if year_key else None
                ),
                "duration_ms": audio.get("duration_ms"),
                "audio_url": audio_src(options, audio) if audio else None,
            }
        )
    payload = {"schema": 1, "archive_title": options.archive_title, "sermons": sermons}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def feed_xml(options: StaticArchiveOptions, states: list[dict[str, Any]]) -> bytes:
    title = options.feed_title or options.archive_title
    description = options.feed_description or f"Sermons from {options.church_name}"
    show_author = options.feed_author or options.church_name
    owner = ""
    if options.feed_owner_email:
        owner_name = options.feed_owner_name or options.church_name
        owner = (
            f"<itunes:owner><itunes:name>{xml_escape(owner_name)}</itunes:name>"
            f"<itunes:email>{xml_escape(options.feed_owner_email)}</itunes:email></itunes:owner>\n"
        )
    artwork = ""
    if options.feed_artwork_url:
        raw_art = options.feed_artwork_url.strip()
        if raw_art.startswith("/") and not raw_art.startswith("//"):
            raw_art = f"{options.base}{raw_art}"
        if safe_href(raw_art):
            art_parts = urlsplit(raw_art)
            if art_parts.scheme.lower() in {"http", "https"} and art_parts.netloc:
                art_attr = xml_escape(raw_art, {'"': "&quot;"})
                artwork = (
                    f'<itunes:image href="{art_attr}"/>\n'
                    f"<image><url>{xml_escape(raw_art)}</url>"
                    f"<title>{xml_escape(title)}</title>"
                    f"<link>{xml_escape(options.base)}</link></image>\n"
                )
    category = ""
    if options.feed_category:
        cat_attr = xml_escape(options.feed_category, {'"': "&quot;"})
        effective_subcategory = (
            "Christianity"
            if options.feed_subcategory is None
            and options.feed_category == "Religion & Spirituality"
            else options.feed_subcategory
        )
        if effective_subcategory:
            sub_attr = xml_escape(effective_subcategory, {'"': "&quot;"})
            category = (
                f'<itunes:category text="{cat_attr}">'
                f'<itunes:category text="{sub_attr}"/></itunes:category>\n'
            )
        else:
            category = f'<itunes:category text="{cat_attr}"/>\n'
    explicit = "true" if options.feed_explicit else "false"
    items = []
    ordered = sorted(
        states, key=lambda s: (s.get("service_date") or "", s.get("slug") or ""), reverse=True
    )
    for original in ordered:
        state = normalize_state(original)
        meta = state["metadata"]
        audio = state.get("audio")
        if not audio:
            continue
        item_heading, _uses_occasion = display_title(state)
        item_title = xml_escape(item_heading)
        link = xml_escape(sermon_url(options, state["canonical_path"]))
        enclosure_url = audio_src(options, audio)
        if not enclosure_url:
            continue
        if options.podcast_op3_prefix and enclosure_url.startswith("https://"):
            # OP3 (https://op3.dev) measures podcast downloads openly and without
            # listener PII: the enclosure URL is rewritten to
            # https://op3.dev/e/<host>/<path>, i.e. the https scheme is stripped
            # from the original URL behind the prefix.
            enclosure_url = f"https://op3.dev/e/{enclosure_url[len('https://') :]}"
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
            seconds = round(audio["duration_ms"] / 1000)
            if seconds > 0:
                duration = f"<itunes:duration>{seconds}</itunes:duration>"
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
    keywords = ""
    if options.feed_keywords and options.feed_keywords.strip():
        keywords = (
            f"<itunes:keywords>{xml_escape(options.feed_keywords.strip())}</itunes:keywords>\n"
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
        f"<itunes:author>{xml_escape(show_author)}</itunes:author>\n"
        f"<itunes:explicit>{explicit}</itunes:explicit>\n"
        f"{artwork}"
        f"{category}"
        f"{keywords}"
        f"{new_feed_url}"
        f"{owner}" + "\n".join(items) + "\n</channel>\n</rss>\n"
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
    return b"User-agent: *\nDisallow: /_meta/\nDisallow: /share/\n"


def latest_json(options: StaticArchiveOptions, states: list[dict[str, Any]]) -> bytes:
    """`latest.json`: the single newest published sermon for embedding widgets."""
    ordered = sorted(
        states,
        key=lambda s: (s.get("service_date") or "", s.get("publication_key") or ""),
        reverse=True,
    )
    sermon: dict[str, Any] | None = None
    if ordered:
        state = normalize_state(ordered[0])
        meta = state["metadata"]
        audio = state.get("audio") or {}
        context = build_browse_data(states, options).context
        preacher_url = None
        if meta.get("preacher"):
            preacher_slug = context.preacher_slugs.get(str(meta["preacher"])) or slugify(
                canonical_person_key(str(meta["preacher"]))
            )
            preacher_url = _absolute_browse_url(options, "preachers", preacher_slug)
        occasion = effective_occasion(meta)
        occasion_url = None
        if occasion:
            occasion_slug = context.occasion_slugs.get(occasion) or slugify(
                canonical_occasion_group(occasion)
            )
            occasion_url = _absolute_browse_url(options, "occasions", occasion_slug)
        year_key = year_key_for_iso(str(state.get("service_date") or ""), context.year_grouping)
        sermon = {
            "publication_key": state.get("publication_key"),
            "slug": state.get("slug"),
            "title": meta.get("title"),
            "display_title": display_title(state)[0],
            "date": state.get("service_date"),
            "preacher": meta.get("preacher"),
            "preacher_url": preacher_url,
            "series": meta.get("series"),
            "occasion": occasion,
            "occasion_url": occasion_url,
            "year_url": (_absolute_browse_url(options, "years", year_key) if year_key else None),
            "topics": list(meta.get("topics") or []),
            "scripture": list(meta.get("scripture") or []),
            "scripture_passages": (
                [passage.json_dict() for passage in lookup_passages(meta.get("scripture") or [])]
                if options.scripture_text == "web"
                else []
            ),
            "scripture_links": [
                {
                    "label": str(ref),
                    "url": f"{options.base}/search/#q={quote(str(ref), safe='')}",
                }
                for ref in meta.get("scripture") or []
            ],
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
            "bulletin_url": bulletin_href(options, state),
            "video_url": video_href(options, state),
            "video": video_payload(options, state),
        }
    payload = {"schema": 1, "sermon": sermon, "archive_url": options.base}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
