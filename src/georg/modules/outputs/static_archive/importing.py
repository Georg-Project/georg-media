# SPDX-License-Identifier: AGPL-3.0-only
"""Legacy sermon import helpers for the static archive (ADR 0007 §3.3).

Pure, offline-testable helpers shared by the admin import wizard and the import
job: CSV parsing, duration parsing, legacy public URL resolution, and HEAD
verification of external audio URLs. Nothing here touches the database, the web
layer, or the network unless the caller passes a real HEAD callable.
"""

import csv
import hashlib
import ipaddress
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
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


@dataclass(frozen=True)
class JsonlImportRow:
    """One validated bulk legacy-import row, independent of module internals."""

    legacy_id: str
    service_date: date
    title: str | None
    url: str | None
    size: int | None
    mime: str | None
    duration_ms: int | None
    key: str | None
    preacher: str | None
    series: str | None
    occasion: str | None
    scripture: tuple[str, ...]
    topics: tuple[str, ...]
    summary: str | None
    transcript_markdown: str | None
    published_at: datetime | None
    feed_guid: str | None
    source_paths: tuple[str, ...]


def _optional_text(value: object, name: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _optional_int(value: object, name: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def _json_scripture(value: object) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    raise ValueError("scripture must be a string or a list of strings")


def _json_string_tuple(value: object, name: str) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        text = value.strip()
        return (text,) if text else ()
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(item.strip() for item in value if item.strip())
    raise ValueError(f"{name} must be a string or a list of strings")


def _json_source_paths(raw: dict[str, object]) -> tuple[str, ...]:
    values: list[str] = []
    single = raw.get("source_path")
    if single is not None:
        if not isinstance(single, str):
            raise ValueError("source_path must be a string")
        values.append(single)
    multiple = raw.get("source_paths")
    if multiple is not None:
        if not isinstance(multiple, list) or not all(isinstance(v, str) for v in multiple):
            raise ValueError("source_paths must be a list of strings")
        values.extend(multiple)
    cleaned: list[str] = []
    for value in values:
        path = value.strip()
        if not path.startswith("/") or path.startswith("//") or ".." in path.split("/"):
            raise ValueError("source paths must be relative URL paths beginning with /")
        if path not in cleaned:
            cleaned.append(path)
    return tuple(cleaned)


def deterministic_legacy_id(
    service_date: date, title: str | None, url: str | None, fingerprint: str | None = None
) -> str:
    """Stable fallback id from the public audio URL, else date + title or row fingerprint."""
    from georg.modules.outputs.static_archive import render

    label = title or "sermon"
    if url:
        basis = url
    elif title or fingerprint is None:
        basis = f"{service_date.isoformat()} {label}"
    else:
        basis = fingerprint
    digest = hashlib.sha256(basis.encode()).hexdigest()[:10]
    return f"{render.slugify(label, 36)}-{digest}"


def parse_jsonl_rows(text: str) -> tuple[list[JsonlImportRow], list[str]]:
    """Parse newline-delimited bulk-import JSON without a byte or row-count cap.

    Every line is one JSON object. `transcript_markdown` is a JSON string and may
    therefore contain escaped newlines; physical blank lines are ignored. Errors
    are line-numbered and non-fatal to parsing so callers can report all bad rows.
    """
    rows: list[JsonlImportRow] = []
    errors: list[str] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            decoded = json.loads(line)
            if not isinstance(decoded, dict):
                raise ValueError("row must be a JSON object")
            raw: dict[str, object] = decoded
            if not isinstance(raw.get("date"), str) or not raw.get("date"):
                raise ValueError("date is required")
            title_raw = raw.get("title")
            if title_raw is not None and not isinstance(title_raw, str):
                raise ValueError("title must be a string")
            service_date = date.fromisoformat(str(raw["date"]))
            title = str(title_raw).strip() if title_raw is not None else ""
            url = _optional_text(raw.get("url"), "url")
            size = _optional_int(raw.get("size"), "size")
            mime = _optional_text(raw.get("mime"), "mime")
            duration_ms = _optional_int(raw.get("duration_ms"), "duration_ms")
            if duration_ms is None:
                duration = raw.get("duration")
                if duration is not None and duration != "":
                    if isinstance(duration, int) and not isinstance(duration, bool):
                        duration_ms = duration * 1000
                    elif isinstance(duration, str):
                        duration_ms = parse_duration_ms(duration)
                    else:
                        raise ValueError("duration must be seconds or MM:SS/HH:MM:SS")
            published_raw = _optional_text(raw.get("published_at"), "published_at")
            published_at = datetime.fromisoformat(published_raw) if published_raw else None
            legacy_id = _optional_text(raw.get("legacy_id"), "legacy_id")
            fingerprint = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            rows.append(
                JsonlImportRow(
                    legacy_id=legacy_id
                    or deterministic_legacy_id(service_date, title, url, fingerprint),
                    service_date=service_date,
                    title=title or None,
                    url=url,
                    size=size,
                    mime=mime,
                    duration_ms=duration_ms,
                    key=_optional_text(raw.get("key"), "key"),
                    preacher=_optional_text(raw.get("preacher"), "preacher"),
                    series=_optional_text(raw.get("series"), "series"),
                    occasion=_optional_text(raw.get("occasion"), "occasion"),
                    scripture=_json_scripture(raw.get("scripture")),
                    topics=_json_string_tuple(raw.get("topics"), "topics"),
                    summary=_optional_text(raw.get("summary"), "summary"),
                    transcript_markdown=_optional_text(
                        raw.get("transcript_markdown"), "transcript_markdown"
                    ),
                    published_at=published_at,
                    feed_guid=_optional_text(raw.get("feed_guid"), "feed_guid"),
                    source_paths=_json_source_paths(raw),
                )
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            errors.append(f"line {line_number}: {exc}")
    return rows, errors


def redirect_csv(mappings: list[tuple[str, str]]) -> str:
    """Deterministic two-column redirect CSV sorted by source path."""
    from io import StringIO

    out = StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(("source_path", "target_url"))
    for source, target in sorted(set(mappings)):
        writer.writerow((source, target))
    return out.getvalue()
