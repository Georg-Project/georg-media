# SPDX-License-Identifier: AGPL-3.0-only
"""Best-effort brand discovery for the static archive admin form.

Fetches a church's public website and extracts brand hints (site title,
`og:site_name`, `theme-color`, CSS custom property accents) to pre-fill the
static archive branding fields. The fetch is SSRF-hardened: only http(s) URLs
resolving to public IPs, no redirects to private hosts, a short timeout, and a
small body cap. All network access is injectable so tests run fully offline.
"""

import ipaddress
import re
import socket
from dataclasses import dataclass, field
from html import unescape
from typing import Protocol
from urllib.parse import urlsplit

MAX_BODY_BYTES = 512 * 1024
FETCH_TIMEOUT = 5.0

HEX_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{6})\b")


class BrandFetchError(Exception):
    """Raised when a brand-discovery fetch cannot complete or is unsafe."""


@dataclass
class BrandHints:
    """Extracted brand hints; any field may be missing."""

    church_name: str | None = None
    archive_title: str | None = None
    accent: str | None = None
    messages: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "church_name": self.church_name,
            "archive_title": self.archive_title,
            "accent": self.accent,
            "messages": list(self.messages),
        }


class Fetcher(Protocol):
    def __call__(self, url: str) -> bytes: ...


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


def _host_is_public(hostname: str) -> bool:
    try:
        infos = socket.getaddrinfo(hostname, None)
    except OSError:
        return False
    return any(_is_public_ip(str(info[4][0])) for info in infos)


def default_fetcher(url: str) -> bytes:
    """SSRF-aware fetch: public hosts only, no redirects to private hosts, short
    timeout, and a hard cap on the body size actually read."""
    import httpx

    parts = urlsplit(url)
    assert parts.hostname is not None
    if not _host_is_public(parts.hostname):
        raise BrandFetchError("The website address does not resolve to a public host.")

    with httpx.Client(
        timeout=FETCH_TIMEOUT,
        follow_redirects=False,
        headers={"User-Agent": "GeorgBrandDiscovery/1.0"},
    ) as client:
        current = url
        for _ in range(5):
            try:
                response = client.get(current)
            except httpx.HTTPError as exc:
                raise BrandFetchError("Could not reach the website.") from exc
            if response.is_redirect:
                location = response.headers.get("location", "")
                if not location:
                    raise BrandFetchError("The website redirected nowhere usable.")
                redirected = validate_public_url(str(response.url.join(location)))
                redir_host = urlsplit(redirected).hostname
                if redir_host is None or not _host_is_public(redir_host):
                    raise BrandFetchError("The website redirects to a private address.")
                current = redirected
                continue
            if response.status_code != 200:
                raise BrandFetchError(f"The website answered with status {response.status_code}.")
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes(16384):
                total += len(chunk)
                if total > MAX_BODY_BYTES:
                    chunks.append(chunk[: len(chunk) - (total - MAX_BODY_BYTES)])
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        raise BrandFetchError("The website redirected too many times.")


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
    content = re.search(r"\bcontent\s*=\s*[\"']([^\"']+)[\"']", match.group(0), re.IGNORECASE)
    return unescape(content.group(1)).strip() if content else None


def extract_brand_hints(html_bytes: bytes) -> BrandHints:
    """Parse best-effort brand hints out of an HTML document."""
    hints = BrandHints()
    html = html_bytes.decode("utf-8", errors="replace")

    og_site = _first_meta(html, prop="og:site_name")
    title_match = re.search(r"<title\b[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
    title = unescape(re.sub(r"\s+", " ", title_match.group(1)).strip()) if title_match else ""
    if title and "|" in title:
        title = title.split("|")[-1].strip() or title
    elif title and " - " in title:
        parts = [p.strip() for p in title.split(" - ") if p.strip()]
        if len(parts) > 1:
            title = parts[-1]

    hints.church_name = og_site or (title if title else None)
    if hints.church_name:
        hints.archive_title = f"{hints.church_name} Sermons"
    elif title:
        hints.archive_title = title

    theme_color = _first_meta(html, name="theme-color")
    if theme_color:
        match = HEX_COLOR_RE.search(theme_color)
        if match:
            hints.accent = match.group(0).lower()

    if hints.accent is None:
        for var in ("--accent", "--primary", "--color-primary", "--primary-color", "--brand"):
            match = re.search(re.escape(var) + r"\s*:\s*(#[0-9a-fA-F]{6})\b", html)
            if match:
                hints.accent = match.group(1).lower()
                break

    if hints.accent is None:
        link_match = re.search(
            r"<a\b[^>]*\bstyle\s*=\s*[\"'][^\"']*color:\s*(#[0-9a-fA-F]{6})",
            html,
            re.IGNORECASE,
        )
        if link_match:
            hints.accent = link_match.group(1).lower()

    if hints.church_name is None and hints.accent is None:
        hints.messages.append("No brand hints found on that page; enter details manually.")
    return hints


def discover_brand(url: str, fetcher: Fetcher | None = None) -> BrandHints:
    """Validate, fetch, and extract brand hints for `url`. Raises BrandFetchError."""
    cleaned = validate_public_url(url)
    fetch = fetcher or default_fetcher
    try:
        body = fetch(cleaned)
    except BrandFetchError:
        raise
    except Exception as exc:
        raise BrandFetchError("Could not reach the website.") from exc
    return extract_brand_hints(body)
