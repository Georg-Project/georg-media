# SPDX-License-Identifier: AGPL-3.0-only
"""Best-effort brand discovery for the static archive admin form.

Fetches a church's public website and extracts brand hints (site title,
`og:site_name`, `theme-color`, CSS custom property accents) to pre-fill the
static archive branding fields. The fetch is SSRF-hardened: only http(s) URLs
resolving to public IPs, no redirects to private hosts, a short timeout, and a
small body cap. All network access is injectable so tests run fully offline.
"""

import http.client
import ipaddress
import re
import socket
import ssl
from dataclasses import dataclass, field
from html import unescape
from typing import Protocol
from urllib.parse import quote, urljoin, urlsplit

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


def default_fetcher(url: str) -> bytes:
    """SSRF-aware fetch: connects only to validated public IPs, re-validates every
    redirect target, uses a short timeout, and caps the body actually read."""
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
        return body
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
    content = re.search(
        r"\bcontent\s*=\s*([\"'])(.*?)\1", match.group(0), re.IGNORECASE | re.DOTALL
    )
    if not content:
        return None
    # Single-line form inputs cannot represent line breaks: collapse them
    # instead of letting adjacent words join when the value is pasted in.
    return " ".join(unescape(content.group(2)).split()) or None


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
