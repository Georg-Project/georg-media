# SPDX-License-Identifier: AGPL-3.0-only
"""Legacy sermon import helpers for the static archive (ADR 0007 §3.3).

Pure, offline-testable helpers shared by the admin import wizard and the import
job: CSV parsing, duration parsing, legacy public URL resolution, and HEAD
verification of external audio URLs. Nothing here touches the database, the web
layer, or the network unless the caller passes a real HEAD callable.
"""

import csv
import ipaddress
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from io import StringIO
from urllib.parse import urlsplit

AUDIO_EXTENSIONS = frozenset({".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac"})
CSV_COLUMNS = (
    "url",
    "date",
    "title",
    "preacher",
    "series",
    "scripture",
    "summary",
    "duration",
)
MAX_CSV_BYTES = 256 * 1024
MAX_CSV_ROWS = 2000

HttpHead = Callable[[str, float], tuple[int, dict[str, str]]]


def _publicly_resolvable(url: str) -> str | None:
    """None when every address `url`'s host resolves to is public; else the reason."""
    import socket

    host = urlsplit(url).hostname
    if not host:
        return "has no host"
    try:
        ipaddress.ip_address(host)
        return None  # literal IPs are already checked by url_safety_error
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        return f"host does not resolve: {exc}"
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (
            address.is_loopback
            or address.is_private
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
            or address.is_unspecified
        ):
            return "resolves to a non-public IP address"
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirect following: each verified URL must answer for itself, and
    following redirects blind would re-open the SSRF surface url_safety_error closes."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> None:
        return None


def _urllib_head(url: str, timeout: float) -> tuple[int, dict[str, str]]:
    problem = _publicly_resolvable(url)
    if problem is not None:
        raise ValueError(f"{url} {problem}")
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, method="HEAD")
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items())
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items())
    except urllib.error.URLError as exc:
        raise ValueError(f"could not reach {url}: {exc.reason}") from exc


def default_head() -> HttpHead:
    return _urllib_head


def is_audio_key(key: str) -> bool:
    lowered = key.lower()
    return any(lowered.endswith(ext) for ext in AUDIO_EXTENSIONS)


def legacy_public_url(legacy_base_url: str, key: str) -> str:
    """Public URL of one legacy object: the configured base joined to the key,
    with each key byte URL-encoded so filenames with spaces or delimiters resolve
    to the same object the bucket serves."""
    from urllib.parse import quote

    return legacy_base_url.rstrip("/") + "/" + quote(key.lstrip("/"), safe="/")


def parse_duration_ms(text: str) -> int | None:
    """Parse `MM:SS`, `HH:MM:SS`, or plain seconds into milliseconds.

    Empty input yields None (duration is optional per ADR 0007 §9 #1); malformed
    input raises ValueError.
    """
    text = text.strip()
    if not text:
        return None
    if re.fullmatch(r"\d+", text):
        return int(text) * 1000
    match = re.fullmatch(r"(?:(\d+):)?([0-5]?\d):([0-5]\d)", text)
    if match is None:
        raise ValueError(f"duration {text!r} must be seconds, MM:SS, or HH:MM:SS")
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    if match.group(1) is None:
        # MM:SS form: the first group is minutes, not hours.
        return (minutes * 60 + seconds) * 1000
    return (hours * 3600 + minutes * 60 + seconds) * 1000


@dataclass(frozen=True)
class CsvRow:
    url: str
    date: str
    title: str
    preacher: str
    series: str
    scripture: str
    summary: str
    duration: str


def parse_csv_rows(text: str) -> tuple[list[CsvRow], list[str]]:
    """Parse the small legacy-import CSV; returns (rows, errors).

    Columns: url,date,title,preacher,series,scripture,summary,duration — the last
    five optional. Errors are row-numbered and non-fatal to parsing so the wizard
    can report every problem at once.
    """
    if len(text.encode()) > MAX_CSV_BYTES:
        return [], [f"CSV is larger than {MAX_CSV_BYTES // 1024} KiB"]
    rows: list[CsvRow] = []
    errors: list[str] = []
    reader = csv.reader(StringIO(text))
    try:
        header = next(reader, None)
    except csv.Error as exc:
        return [], [f"CSV parse error: {exc}"]
    if header is None:
        return [], ["CSV is empty"]
    columns = [cell.strip().lower() for cell in header]
    if "url" not in columns or "date" not in columns or "title" not in columns:
        return [], ["CSV header must include at least: url,date,title"]
    index = {name: columns.index(name) for name in CSV_COLUMNS if name in columns}

    def cell(record: list[str], name: str) -> str:
        position = index.get(name)
        if position is None or position >= len(record):
            return ""
        return record[position].strip()

    for line_number, record in enumerate(reader, start=2):
        if len(rows) >= MAX_CSV_ROWS:
            errors.append(f"CSV has more than {MAX_CSV_ROWS} rows; remaining rows ignored")
            break
        if not any(cell.strip() for cell in record):
            continue
        rows.append(
            CsvRow(
                url=cell(record, "url"),
                date=cell(record, "date"),
                title=cell(record, "title"),
                preacher=cell(record, "preacher"),
                series=cell(record, "series"),
                scripture=cell(record, "scripture"),
                summary=cell(record, "summary"),
                duration=cell(record, "duration"),
            )
        )
        if len(record) > len(columns):
            errors.append(f"row {line_number}: more values than header columns")
    return rows, errors


def url_safety_error(url: str, *, managed_prefixes: tuple[str, ...] = ()) -> str | None:
    """None when `url` is an importable public https URL; otherwise the reason.

    Rejects non-https URLs, SSRF-shaped hosts (localhost, IP literals in
    loopback/private/link-local/reserved ranges), and URLs pointing at
    Georg-managed archive content.
    """
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        return "must be an absolute https:// URL"
    if any(url.startswith(prefix) for prefix in managed_prefixes):
        return "points at Georg-managed archive content, not a legacy object"
    host = parts.hostname or ""
    if host.lower() in ("localhost", "localhost.localdomain"):
        return "points at a loopback host, not a public legacy object"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        return "points at a non-public IP address, not a public legacy object"
    return None


AUDIO_MIME_PREFIXES = ("audio/",)
AUDIO_MIME_TYPES = frozenset(
    {"application/ogg", "application/octet-stream"}  # tolerated legacy misconfigurations
)


def verify_audio_url(
    url: str,
    *,
    head_fn: HttpHead | None = None,
    managed_prefixes: tuple[str, ...] = (),
    timeout: float = 10.0,
) -> tuple[int, str] | str:
    """HEAD-verify one external audio URL.

    Returns `(size, mime)` on success, or a plain-language error string. Success
    requires HTTP 200 or 206, a positive Content-Length, and an audio
    Content-Type. Never follows non-https redirects implicitly because the URL
    itself must already be https.
    """
    problem = url_safety_error(url, managed_prefixes=managed_prefixes)
    if problem is not None:
        return problem
    head_fn = head_fn or _urllib_head
    try:
        status, headers = head_fn(url, timeout)
    except Exception as exc:
        return f"HEAD request failed: {exc}"
    if status not in (200, 206):
        return f"HEAD returned HTTP {status}, expected 200 or 206"
    normalized = {key.lower(): value for key, value in headers.items()}
    try:
        size = int(normalized.get("content-length", "0"))
    except ValueError:
        return "HEAD response has a malformed Content-Length"
    if size <= 0:
        return "HEAD response has no positive Content-Length"
    mime = normalized.get("content-type", "").split(";")[0].strip().lower()
    if not mime:
        return "HEAD response has no Content-Type"
    if not (mime.startswith(AUDIO_MIME_PREFIXES) or mime in AUDIO_MIME_TYPES):
        return f"HEAD Content-Type {mime!r} is not audio"
    return size, mime
