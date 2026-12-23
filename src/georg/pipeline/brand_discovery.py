# SPDX-License-Identifier: AGPL-3.0-only
"""Best-effort brand discovery from a church's public website.

Fetches the site (SSRF-hardened: only http(s) URLs resolving to public IPs, no
redirects to private hosts, a short timeout, and strict byte caps) and extracts
brand candidates deterministically: names, colors, and image URLs. An optional
selector — normally backed by Georg's configured local LLM — then picks among
those exact candidates; every pick is validated against the extracted candidate
lists so a hallucinated color or URL can never pass, and any selector failure
falls back to the deterministic first choice. All network and model access is
injectable so tests run fully offline.
"""

import colorsys
import http.client
import ipaddress
import json
import re
import socket
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from html import unescape
from typing import Protocol
from urllib.parse import quote, urljoin, urlsplit

MAX_BODY_BYTES = 512 * 1024
MAX_CSS_BYTES = 256 * 1024
MAX_STYLESHEETS = 2
FETCH_TIMEOUT = 5.0

HEX_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{6})\b")
_ASCII_WHITESPACE = " \t\n\f\r"

_TITLE_SEPARATORS = ("|", " \u2014 ", " \u2013 ", " - ")

ACCENT_VARS = (
    "--accent",
    "--accent-color",
    "--color-accent",
    "--primary",
    "--color-primary",
    "--primary-color",
    "--brand",
    "--brand-color",
    "--wp--preset--color--primary",
    "--theme-primary",
    "--link-color",
)
BACKGROUND_VARS = (
    "--background",
    "--background-color",
    "--bg",
    "--color-background",
    "--color-bg",
    "--surface",
    "--page-bg",
    "--site-background",
    "--wp--preset--color--base",
)
# Browser-default link blues: only ever a last-resort accent.
GENERIC_BLUES = frozenset({"#0099ff", "#0088ff", "#0000ee"})


class BrandFetchError(Exception):
    """Raised when a brand-discovery fetch cannot complete or is unsafe."""


@dataclass(frozen=True)
class LogoInfo:
    """Presentation metadata for one logo URL, extracted only for selector hints."""

    url: str
    width: int | None = None
    height: int | None = None
    srcset_width: int | None = None


@dataclass(frozen=True)
class BrandCandidates:
    """Grounded brand candidates extracted from the page, each tuple ordered by
    deterministic preference (best first). The selector — LLM or rules — may only
    ever pick exact members of these lists."""

    church_names: tuple[str, ...] = ()
    accent_colors: tuple[str, ...] = ()
    background_colors: tuple[str, ...] = ()
    logo_urls: tuple[str, ...] = ()
    favicon_urls: tuple[str, ...] = ()
    homepage: bool = True
    logo_info: tuple[LogoInfo, ...] = ()


@dataclass
class BrandHints:
    """Selected brand hints; any field may be missing."""

    church_name: str | None = None
    archive_title: str | None = None
    accent: str | None = None
    background: str | None = None
    logo_url: str | None = None
    favicon_url: str | None = None
    messages: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "church_name": self.church_name,
            "archive_title": self.archive_title,
            "accent": self.accent,
            "background": self.background,
            "logo_url": self.logo_url,
            "favicon_url": self.favicon_url,
            "messages": list(self.messages),
        }


class Fetcher(Protocol):
    def __call__(self, url: str) -> bytes: ...


# A selector picks among grounded candidates; the return maps brand keys to exact
# candidate strings (or None). Implemented by the local LLM glue or test fakes.
BrandSelector = Callable[[BrandCandidates], Mapping[str, object]]


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_public_url(url: str) -> str:
    """Validate that `url` is an http(s) URL whose host is not a private/loopback
    address literal. Returns the cleaned URL or raises BrandFetchError."""
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise BrandFetchError("That is not a valid URL.") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BrandFetchError("Enter a full http(s) URL, e.g. https://example.org.")
    try:
        ipaddress.ip_address(parts.hostname)
    except ValueError:
        pass  # hostname, resolved and re-checked at connect time
    else:
        if not _is_public_ip(parts.hostname):
            raise BrandFetchError("That address is not a public website.")
    return url


def _connect_validated(host: str, port: int, timeout: float) -> socket.socket:
    """Connect to `host` using only public IPs: private/loopback/link-local answers are
    never even attempted, so DNS answers mixing public and private records cannot steer
    the connection onto an internal service."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise BrandFetchError("The website address does not resolve.") from exc
    last_error: OSError | None = None
    attempted = False
    for family, stype, proto, _canon, sockaddr in infos:
        if not _is_public_ip(str(sockaddr[0])):
            continue
        attempted = True
        sock = socket.socket(family, stype, proto)
        sock.settimeout(timeout)
        try:
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    if not attempted:
        raise BrandFetchError("The website address does not resolve to a public host.")
    raise BrandFetchError("Could not reach the website.") from last_error


class _ValidatedHTTPConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = _connect_validated(self.host, self.port, self.timeout or FETCH_TIMEOUT)


class _ValidatedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        raw = _connect_validated(self.host, self.port, self.timeout or FETCH_TIMEOUT)
        context = ssl.create_default_context()
        self.sock = context.wrap_socket(raw, server_hostname=self.host)


def _fetch_once(url: str) -> tuple[int, dict[str, str], bytes]:
    """One validated HTTP GET; the body is capped at MAX_BODY_BYTES as it is read."""
    parts = urlsplit(url)
    host = parts.hostname
    assert host is not None
    port = parts.port or (443 if parts.scheme == "https" else 80)
    cls = _ValidatedHTTPSConnection if parts.scheme == "https" else _ValidatedHTTPConnection
    conn = cls(host, port, timeout=FETCH_TIMEOUT)
    # http.client requires an ASCII request target; quote any non-ASCII or
    # control characters in the path and query.
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        path += "?" + quote(parts.query, safe="/?%:@!$&'()*+,;=-._~=")
    try:
        conn.request(
            "GET",
            path,
            headers={
                "Host": host if parts.port is None else f"{host}:{port}",
                "User-Agent": "GeorgBrandDiscovery/1.0",
                "Accept": "text/html",
                "Connection": "close",
            },
        )
        response = conn.getresponse()
        headers = {k.lower(): v for k, v in response.getheaders()}
        body = response.read(MAX_BODY_BYTES + 1)[:MAX_BODY_BYTES]
        return response.status, headers, body
    except (OSError, http.client.HTTPException) as exc:
        raise BrandFetchError("Could not reach the website.") from exc
    finally:
        conn.close()


def _fetch_redirects(url: str) -> tuple[bytes, str]:
    """SSRF-aware fetch returning the body and the final URL after redirects, so
    relative references resolve against the document's real base."""
    current = url
    for _ in range(5):
        parts = urlsplit(current)
        host = parts.hostname
        if host is None:
            raise BrandFetchError("That is not a valid URL.")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not _is_public_ip(host):
                raise BrandFetchError("That address is not a public website.")
        status, headers, body = _fetch_once(current)
        if status in (301, 302, 303, 307, 308):
            location = headers.get("location", "")
            if not location:
                raise BrandFetchError("The website redirected nowhere usable.")
            current = validate_public_url(urljoin(current, location))
            continue
        if status != 200:
            raise BrandFetchError(f"The website answered with status {status}.")
        return body, current
    raise BrandFetchError("The website redirected too many times.")


def default_fetcher(url: str) -> bytes:
    """SSRF-aware fetch: connects only to validated public IPs, re-validates every
    redirect target, uses a short timeout, and caps the body actually read."""
    return _fetch_redirects(url)[0]


def _first_meta(html: str, *, prop: str | None = None, name: str | None = None) -> str | None:
    if prop:
        pattern = re.compile(
            r"<meta\b[^>]*\bproperty\s*=\s*[\"']" + re.escape(prop) + r"[\"'][^>]*>", re.IGNORECASE
        )
    else:
        assert name is not None
        pattern = re.compile(
            r"<meta\b[^>]*\bname\s*=\s*[\"']" + re.escape(name) + r"[\"'][^>]*>", re.IGNORECASE
        )
    match = pattern.search(html)
    if not match:
        return None
    content = re.search(
        r"\bcontent\s*=\s*([\"'])(.*?)\1", match.group(0), re.IGNORECASE | re.DOTALL
    )
    if not content:
        return None
    # Single-line form inputs cannot represent line breaks: collapse them
    # instead of letting adjacent words join when the value is pasted in.
    return " ".join(unescape(content.group(2)).split()) or None


def normalize_color(value: str) -> str | None:
    """Normalize a CSS color to lowercase `#rrggbb`: `#rgb` is expanded and
    `rgb(r, g, b)` converted. Anything else returns None."""
    value = value.strip().lower()
    match = re.fullmatch(r"#([0-9a-f]{3})", value)
    if match:
        digits = match.group(1)
        return "#" + "".join(c * 2 for c in digits)
    if re.fullmatch(r"#[0-9a-f]{6}", value):
        return value
    match = re.fullmatch(r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", value)
    if match:
        r, g, b = (int(match.group(i)) for i in (1, 2, 3))
        if max(r, g, b) <= 255:
            return f"#{r:02x}{g:02x}{b:02x}"
    return None


_GENERIC_PAGE_TITLES = frozenset({"home", "homepage", "welcome", "index"})


def _split_title(title: str, *, homepage: bool) -> str:
    """Pick the site-name segment of a `<title>`: on a homepage the site name
    leads (`First Lutheran Church | Springfield`) unless the leading segment is
    a generic page label (`Home | First Lutheran Church`), and on a subpage it
    trails (`Sermons | First Lutheran Church`)."""
    for sep in _TITLE_SEPARATORS:
        if sep in title:
            parts = [p.strip() for p in title.split(sep) if p.strip()]
            if len(parts) > 1:
                if homepage:
                    if parts[0].lower() in _GENERIC_PAGE_TITLES:
                        return parts[-1]
                    return parts[0]
                return parts[-1]
    return title


def _dedup(items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _inline_styles(html: str) -> str:
    return "\n".join(
        match.group(1)
        for match in re.finditer(r"<style\b[^>]*>(.*?)</style>", html, re.IGNORECASE | re.DOTALL)
    )


def _custom_properties(css: str) -> dict[str, str]:
    """CSS custom properties in cascade order; later declarations win."""
    props: dict[str, str] = {}
    for match in re.finditer(r"(--[A-Za-z0-9_-]+)\s*:\s*([^;{}]+)\s*[;}]", css):
        props[match.group(1).lower()] = match.group(2).strip()
    return props


def _saturation_lightness(color: str) -> tuple[float, float]:
    r, g, b = (int(color[i : i + 2], 16) / 255 for i in (1, 3, 5))
    _hue, lightness, saturation = colorsys.rgb_to_hls(r, g, b)
    return saturation, lightness


def _body_backgrounds(css: str) -> list[str]:
    """`background`/`background-color` colors declared on `body`, `html`, or `:root`."""
    found: list[str] = []
    for match in re.finditer(
        r"(?:^|[}]|\n)\s*(body|html|:root)\b[^{}]*\{([^{}]*)\}", css, re.IGNORECASE
    ):
        block = match.group(2)
        for decl in re.finditer(r"background(?:-color)?\s*:\s*([^;{}]+)", block, re.IGNORECASE):
            color_match = re.search(
                r"#[0-9a-fA-F]{3,6}\b|rgb\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*\)",
                decl.group(1),
            )
            if color_match:
                normalized = normalize_color(color_match.group(0))
                if normalized:
                    found.append(normalized)
    return found


def _palette_colors(props: Mapping[str, str]) -> list[str]:
    colors: list[str] = []
    for value in props.values():
        color_match = re.search(
            r"#[0-9a-fA-F]{3,6}\b|rgb\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*\)", value
        )
        if color_match:
            normalized = normalize_color(color_match.group(0))
            if normalized:
                colors.append(normalized)
    return colors


def _accent_order(props: Mapping[str, str]) -> list[str]:
    ordered: list[str] = []
    for var in ACCENT_VARS:
        if var in props:
            normalized = normalize_color(props[var])
            if normalized:
                ordered.append(normalized)
    return ordered


def _background_order(props: Mapping[str, str]) -> list[str]:
    ordered: list[str] = []
    for var in BACKGROUND_VARS:
        if var in props:
            normalized = normalize_color(props[var])
            if normalized:
                ordered.append(normalized)
    return ordered


def _attr(tag: str, name: str) -> str | None:
    match = re.search(
        r"(?<![A-Za-z0-9_:-])" + re.escape(name) + r"\s*=\s*([\"'])(.*?)\1",
        tag,
        re.IGNORECASE | re.DOTALL,
    )
    return unescape(match.group(2)).strip() if match else None


def _resolve_url(base_url: str, href: str) -> str | None:
    """Resolve a page-relative URL against the page and SSRF-validate it; unsafe
    or unresolvable references are dropped silently."""
    if not base_url or not href or href.startswith(("data:", "javascript:", "#")):
        return None
    try:
        return validate_public_url(urljoin(base_url, href))
    except (BrandFetchError, ValueError):
        return None


def _raster_preference(url: str) -> int:
    """Lower is better: raster formats Georg's asset validation accepts first,
    SVG last (it can carry active content and is rejected at upload)."""
    path = urlsplit(url).path.lower()
    if path.endswith((".png", ".ico")):
        return 0
    if path.endswith(".webp"):
        return 1
    if path.endswith((".jpg", ".jpeg", ".gif")):
        return 2
    if path.endswith(".svg"):
        return 4
    return 3


def _favicon_candidates(html: str, base_url: str) -> list[str]:
    ranked: list[tuple[int, int, str]] = []
    for index, match in enumerate(re.finditer(r"<link\b[^>]*>", html, re.IGNORECASE | re.DOTALL)):
        tag = match.group(0)
        rel = (_attr(tag, "rel") or "").lower()
        if "icon" not in rel:
            continue
        href = _attr(tag, "href")
        if not href:
            continue
        url = _resolve_url(base_url, href)
        if url is None:
            continue
        apple = 0 if "apple-touch-icon" in rel else 1
        ranked.append((_raster_preference(url), apple + index, url))
    ranked.sort()
    return [url for _pref, _order, url in ranked]


def _dimension_attr(tag: str, name: str) -> int | None:
    value = _attr(tag, name)
    if value is None or not re.fullmatch(r"\d{1,5}", value):
        return None
    dimension = int(value)
    return dimension if dimension > 0 else None


def _srcset_entries(srcset: str) -> list[tuple[str, list[str]]]:
    """Linear srcset tokenization following the HTML comma-in-URL rule."""
    entries: list[tuple[str, list[str]]] = []
    position = 0
    length = len(srcset)
    while True:
        while position < length and (
            srcset[position] in _ASCII_WHITESPACE or srcset[position] == ","
        ):
            position += 1
        if position >= length:
            return entries

        start = position
        while position < length and srcset[position] not in _ASCII_WHITESPACE:
            position += 1
        url = srcset[start:position]
        if url.endswith(","):
            url = url.rstrip(",")
            if url:
                entries.append((url, []))
            continue

        while position < length and srcset[position] in _ASCII_WHITESPACE:
            position += 1
        descriptors: list[str] = []
        current: list[str] = []
        in_parens = False
        while True:
            if position >= length:
                if current:
                    descriptors.append("".join(current))
                break
            char = srcset[position]
            if in_parens:
                current.append(char)
                if char == ")":
                    in_parens = False
                position += 1
                continue
            if char == "(":
                current.append(char)
                in_parens = True
                position += 1
                continue
            if char == ",":
                if current:
                    descriptors.append("".join(current))
                position += 1
                break
            if char in _ASCII_WHITESPACE:
                if current:
                    descriptors.append("".join(current))
                    current = []
                position += 1
                continue
            current.append(char)
            position += 1
        entries.append((url, descriptors))


def _srcset_width_urls(srcset: str | None, base_url: str) -> list[tuple[int, str]]:
    """Width-described responsive image URLs, resolved and SSRF-validated."""
    if not srcset:
        return []
    variants: list[tuple[int, str]] = []
    seen: set[str] = set()
    for raw_url, descriptors in _srcset_entries(srcset):
        if len(descriptors) != 1 or not re.fullmatch(r"\d+w", descriptors[0]):
            continue
        width = int(descriptors[0][:-1])
        url = _resolve_url(base_url, raw_url)
        if width > 0 and url is not None and url not in seen:
            seen.add(url)
            variants.append((width, url))
    return variants


def _srcset_width_rank(width: int) -> tuple[int, int, int]:
    if width < 640:
        interval_distance = 640 - width
    elif width > 800:
        interval_distance = width - 800
    else:
        interval_distance = 0
    return (interval_distance, abs(width - 700), width)


def _logo_candidates(html: str, base_url: str) -> list[LogoInfo]:
    header_text = "\n".join(
        match.group(0)
        for match in re.finditer(
            r"<(?:header|nav)\b[^>]*>.*?</(?:header|nav)>", html, re.IGNORECASE | re.DOTALL
        )
    )
    scored: list[tuple[int, int, int, LogoInfo]] = []
    for index, match in enumerate(re.finditer(r"<img\b[^>]*>", html, re.IGNORECASE | re.DOTALL)):
        tag = match.group(0)
        src = _attr(tag, "src")
        srcset = _attr(tag, "srcset")
        src_url = _resolve_url(base_url, src) if src else None
        srcset_variants = _srcset_width_urls(srcset, base_url)
        if src_url is None and not srcset_variants:
            continue
        signal = " ".join(
            part
            for part in (
                _attr(tag, "alt"),
                _attr(tag, "class"),
                _attr(tag, "id"),
                src,
                srcset,
            )
            if part
        ).lower()
        score = 0
        if tag in header_text:
            score += 2
        if "logo" in signal or "brand" in signal:
            score += 2
        if score == 0:
            continue

        suitable = sorted(
            ((width, url) for width, url in srcset_variants if 300 <= width <= 1200),
            key=lambda item: _srcset_width_rank(item[0]),
        )
        oversized = sorted(
            ((width, url) for width, url in srcset_variants if not 300 <= width <= 1200),
            key=lambda item: _srcset_width_rank(item[0]),
        )
        width = _dimension_attr(tag, "width")
        height = _dimension_attr(tag, "height")
        ordered: list[tuple[str, int | None]] = [(url, width) for width, url in suitable]
        if src_url is not None:
            ordered.append((src_url, None))
        ordered.extend((url, width) for width, url in oversized)

        group_rank = -score * 100 + min(_raster_preference(url) for url, _width in ordered)
        emitted: set[str] = set()
        order = 0
        for url, srcset_width in ordered:
            if url in emitted:
                continue
            emitted.add(url)
            scored.append(
                (
                    group_rank,
                    index,
                    order,
                    LogoInfo(url=url, width=width, height=height, srcset_width=srcset_width),
                )
            )
            order += 1
    scored.sort()
    infos = [info for _score, _index, _order, info in scored]
    # Fallbacks: the apple-touch-icon is usually a square brand mark; og:image is
    # the site's own chosen representation.
    for match in re.finditer(r"<link\b[^>]*>", html, re.IGNORECASE | re.DOTALL):
        tag = match.group(0)
        if "apple-touch-icon" in (_attr(tag, "rel") or "").lower():
            href = _attr(tag, "href")
            if href:
                fallback_url = _resolve_url(base_url, href)
                if fallback_url:
                    infos.append(LogoInfo(url=fallback_url))
    og_image = _first_meta(html, prop="og:image")
    if og_image:
        fallback_url = _resolve_url(base_url, og_image)
        if fallback_url:
            infos.append(LogoInfo(url=fallback_url))
    return infos


def extract_brand_candidates(
    html_bytes: bytes,
    *,
    base_url: str = "",
    homepage: bool = True,
    extra_css: str = "",
) -> BrandCandidates:
    """Parse grounded brand candidates out of an HTML document plus any external
    stylesheet text. Every returned URL is already resolved and SSRF-validated."""
    html = html_bytes.decode("utf-8", errors="replace")
    css = _inline_styles(html) + "\n" + extra_css
    props = _custom_properties(css)

    names: list[str] = []
    og_site = _first_meta(html, prop="og:site_name")
    title_match = re.search(r"<title\b[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
    title = unescape(re.sub(r"\s+", " ", title_match.group(1)).strip()) if title_match else ""
    segment = _split_title(title, homepage=homepage) if title else ""
    if og_site:
        names.append(og_site)
    if segment:
        names.append(segment)
    if title and title != segment:
        names.append(title)
    h1_match = re.search(r"<h1\b[^>]*>(.*?)</h1>", html, re.IGNORECASE | re.DOTALL)
    if h1_match:
        h1 = unescape(re.sub(r"<[^>]+>|\s+", " ", h1_match.group(1))).strip()
        if h1:
            names.append(h1)

    accents = _accent_order(props)
    theme_color = _first_meta(html, name="theme-color")
    if theme_color:
        normalized = normalize_color(theme_color)
        if normalized:
            accents.insert(0, normalized)
    link_match = re.search(
        r"<a\b[^>]*\bstyle\s*=\s*[\"'][^\"']*color:\s*(#[0-9a-fA-F]{3,6}|rgb\([^)]+\))",
        html,
        re.IGNORECASE,
    )
    if link_match:
        normalized = normalize_color(link_match.group(1))
        if normalized:
            accents.append(normalized)
    palette = _palette_colors(props)
    saturated = sorted(
        (c for c in set(palette) if _saturation_lightness(c)[0] >= 0.12),
        key=lambda c: -_saturation_lightness(c)[0],
    )
    rich = [c for c in saturated if c not in GENERIC_BLUES]
    generic = [c for c in saturated if c in GENERIC_BLUES]
    accents.extend(rich + generic)

    backgrounds = _background_order(props)
    backgrounds.extend(c for c in _body_backgrounds(css))
    light = sorted(
        (c for c in set(palette) if _saturation_lightness(c)[1] >= 0.8),
        key=lambda c: -_saturation_lightness(c)[1],
    )
    tinted = [c for c in light if c != "#ffffff"]
    backgrounds.extend(tinted + [c for c in light if c == "#ffffff"])

    logo_info_unfiltered = _logo_candidates(html, base_url)
    logo_urls = _dedup([info.url for info in logo_info_unfiltered])
    logo_info: list[LogoInfo] = []
    seen_logo_info: set[str] = set()
    for info in logo_info_unfiltered:
        if info.url in logo_urls and info.url not in seen_logo_info:
            seen_logo_info.add(info.url)
            logo_info.append(info)

    return BrandCandidates(
        church_names=_dedup(names),
        accent_colors=_dedup(accents),
        background_colors=_dedup(backgrounds),
        logo_urls=logo_urls,
        favicon_urls=_dedup(_favicon_candidates(html, base_url)),
        homepage=homepage,
        logo_info=tuple(logo_info),
    )


def select_brand_hints(
    candidates: BrandCandidates, selector: BrandSelector | None = None
) -> BrandHints:
    """Pick the final hints: the selector's choice when it names an exact extracted
    candidate, otherwise the deterministic first candidate per field. A selector
    that raises or returns unusable data changes nothing."""
    picks: Mapping[str, object] = {}
    if selector is not None:
        try:
            picks = selector(candidates)
        except Exception:
            picks = {}

    def pick(key: str, choices: tuple[str, ...]) -> str | None:
        chosen = picks.get(key)
        if isinstance(chosen, str) and chosen in choices:
            return chosen
        return choices[0] if choices else None

    hints = BrandHints(
        church_name=pick("church_name", candidates.church_names),
        accent=pick("accent", candidates.accent_colors),
        background=pick("background", candidates.background_colors),
        logo_url=pick("logo_url", candidates.logo_urls),
        favicon_url=pick("favicon_url", candidates.favicon_urls),
    )
    if hints.church_name:
        hints.archive_title = f"{hints.church_name} Sermons"
    if hints.church_name is None and hints.accent is None:
        hints.messages.append("No brand hints found on that page; enter details manually.")
    return hints


_LLM_PROMPT = """You are picking a church's brand identity from candidates extracted \
from its website. Reply with ONLY a JSON object, no commentary.

Rules:
- "church_name": the church's own name (never a city, page title, or slogan alone).
- "accent": the main brand color, as one of the exact accent candidate strings.
- "background": the page background color, as one of the exact background candidate strings.
- "logo_url": the URL of the church's logo image, exactly as listed.
- When both a horizontal header wordmark/logo and a small square touch-icon or favicon
  are present, prefer the horizontal header wordmark/logo.
- Dimension and aspect hints in square brackets are descriptive only; never copy them into the URL.
- "favicon_url": the URL of the site's favicon, exactly as listed.
- Use null for anything you cannot ground in the candidates.

Candidates:
{listing}

JSON object:"""


def _listing(candidates: BrandCandidates) -> str:
    def fmt(label: str, values: tuple[str, ...]) -> str:
        if not values:
            return f"{label}: (none found)"
        return label + ":\n" + "\n".join(f"  {i + 1}. {v}" for i, v in enumerate(values))

    def fmt_logos() -> str:
        if not candidates.logo_urls:
            return "logo_url candidates: (none found)"
        info_by_url = {info.url: info for info in candidates.logo_info}
        lines = []
        for index, url in enumerate(candidates.logo_urls):
            info = info_by_url.get(url)
            hints: list[str] = []
            if info is not None:
                if info.width is not None and info.height is not None:
                    aspect = info.width / info.height
                    hints.append(f"declared {info.width}x{info.height}, aspect {aspect:.2f}:1")
                if info.srcset_width is not None:
                    hints.append(f"responsive width {info.srcset_width}px")
            suffix = f" [{'; '.join(hints)}]" if hints else ""
            lines.append(f"  {index + 1}. {url}{suffix}")
        return "logo_url candidates:\n" + "\n".join(lines)

    return "\n".join(
        (
            fmt("church_name candidates", candidates.church_names),
            fmt("accent color candidates", candidates.accent_colors),
            fmt("background color candidates", candidates.background_colors),
            fmt_logos(),
            fmt("favicon_url candidates", candidates.favicon_urls),
        )
    )


def extract_llm_json(reply: str) -> dict[str, object]:
    """Parse the selector's strict JSON object out of a chat reply, tolerating
    thinking blocks and surrounding prose. Raises ValueError when no object parse."""
    text = re.sub(r"<think\b[^>]*>.*?</think>", "", reply, flags=re.IGNORECASE | re.DOTALL)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in reply")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    return dict(data)


def make_llm_selector(complete: Callable[[str], str]) -> BrandSelector:
    """Build a BrandSelector around a prompt→text completion function (Georg's
    configured local LLM in production, a fake in tests). The prompt carries only
    the extracted candidates, never the raw page."""

    def select(candidates: BrandCandidates) -> Mapping[str, object]:
        prompt = _LLM_PROMPT.format(listing=_listing(candidates))
        reply = complete(prompt)
        try:
            data = extract_llm_json(reply)
        except (ValueError, json.JSONDecodeError):
            return {}
        return {
            key: data.get(key)
            for key in ("church_name", "accent", "background", "logo_url", "favicon_url")
        }

    return select


def _stylesheet_urls(html: str, base_url: str) -> list[str]:
    urls: list[str] = []
    for match in re.finditer(r"<link\b[^>]*>", html, re.IGNORECASE | re.DOTALL):
        tag = match.group(0)
        rel = (_attr(tag, "rel") or "").lower()
        if "stylesheet" not in rel:
            continue
        href = _attr(tag, "href")
        if not href:
            continue
        url = _resolve_url(base_url, href)
        if url is not None and url not in urls:
            urls.append(url)
        if len(urls) >= MAX_STYLESHEETS:
            break
    return urls


def fetch_brand_image(url: str, *, max_bytes: int, fetcher: Fetcher | None = None) -> bytes | None:
    """SSRF-safely download a discovered logo/favicon URL, enforcing the byte cap.
    Returns None on any failure — a missing image never fails discovery."""
    fetch = fetcher or default_fetcher
    try:
        cleaned = validate_public_url(url)
        data = fetch(cleaned)
    except Exception:
        return None
    if not data or len(data) > max_bytes:
        return None
    return data


def _has_image_metrics(info: LogoInfo) -> bool:
    return info.srcset_width is not None or (info.width is not None and info.height is not None)


def _merge_candidates(primary: BrandCandidates, secondary: BrandCandidates) -> BrandCandidates:
    """Merge two extracted candidate sets, keeping `primary` (e.g. site root
    homepage) candidates ahead of `secondary` (e.g. a subpage) without duplicates.
    Dimensioned/responsive logo images always rank ahead of bare icon fallbacks."""
    combined_info = (*primary.logo_info, *secondary.logo_info)
    ranked_info = [
        *(info for info in combined_info if _has_image_metrics(info)),
        *(info for info in combined_info if not _has_image_metrics(info)),
    ]
    logo_info: list[LogoInfo] = []
    seen: set[str] = set()
    for info in ranked_info:
        if info.url not in seen:
            seen.add(info.url)
            logo_info.append(info)
    logo_urls = _dedup(
        [*(info.url for info in logo_info), *primary.logo_urls, *secondary.logo_urls]
    )
    return BrandCandidates(
        church_names=_dedup([*primary.church_names, *secondary.church_names]),
        accent_colors=_dedup([*primary.accent_colors, *secondary.accent_colors]),
        background_colors=_dedup([*primary.background_colors, *secondary.background_colors]),
        logo_urls=logo_urls,
        favicon_urls=_dedup([*primary.favicon_urls, *secondary.favicon_urls]),
        homepage=primary.homepage or secondary.homepage,
        logo_info=tuple(logo_info),
    )


def _extract_page_candidates(
    body: bytes, *, base: str, homepage: bool, fetch: Fetcher
) -> BrandCandidates:
    html = body.decode("utf-8", errors="replace")
    css_texts: list[str] = []
    for css_url in _stylesheet_urls(html, base):
        try:
            css_texts.append(fetch(css_url)[:MAX_CSS_BYTES].decode("utf-8", errors="replace"))
        except Exception:
            continue  # a missing stylesheet never fails discovery
    return extract_brand_candidates(
        body, base_url=base, homepage=homepage, extra_css="\n".join(css_texts)
    )


def discover_brand_full(
    url: str, *, fetcher: Fetcher | None = None, selector: BrandSelector | None = None
) -> tuple[BrandHints, BrandCandidates]:
    """Validate, fetch, and extract brand hints plus the grounded candidates they
    were picked from (callers use the full candidate lists to fall back when the
    selected image fails validation). Raises BrandFetchError only when the page
    itself cannot be fetched; stylesheet and image failures degrade gracefully."""
    cleaned = validate_public_url(url)
    fetch = fetcher or default_fetcher
    # Injected fetchers are simple URL-keyed fakes (tests): the input URL is the
    # base. The real fetch follows redirects, so relative references must resolve
    # against the final document URL, not the originally requested one.
    try:
        if fetcher is None:
            body, base = _fetch_redirects(cleaned)
        else:
            body, base = fetch(cleaned), cleaned
    except BrandFetchError:
        raise
    except Exception as exc:
        raise BrandFetchError("Could not reach the website.") from exc

    # Homepage detection follows the configured URL, not the redirect target:
    # a root URL often redirects to a localized path (`/en/`) yet is still the
    # site's homepage, whose `<title>` leads with the site name.
    parts = urlsplit(cleaned)
    homepage = parts.path in ("", "/")
    candidates = _extract_page_candidates(body, base=base, homepage=homepage, fetch=fetch)

    # When `church_url` points to a subpage (e.g. `/worship-teaching/sermons`),
    # also check the site root homepage best-effort: the full church name and
    # horizontal header wordmark often live only on the homepage.
    if not homepage:
        root_url = f"{parts.scheme}://{parts.netloc}/"
        try:
            root_cleaned = validate_public_url(root_url)
            if fetcher is None:
                root_body, root_base = _fetch_redirects(root_cleaned)
            else:
                root_body, root_base = fetch(root_cleaned), root_cleaned
            root_candidates = _extract_page_candidates(
                root_body, base=root_base, homepage=True, fetch=fetch
            )
            candidates = _merge_candidates(root_candidates, candidates)
        except Exception:
            pass

    return select_brand_hints(candidates, selector), candidates


def discover_brand(
    url: str, *, fetcher: Fetcher | None = None, selector: BrandSelector | None = None
) -> BrandHints:
    """Validate, fetch, and extract brand hints for `url`. Raises BrandFetchError
    only when the page itself cannot be fetched; stylesheet and image failures
    degrade gracefully."""
    return discover_brand_full(url, fetcher=fetcher, selector=selector)[0]
