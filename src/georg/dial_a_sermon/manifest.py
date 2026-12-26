# SPDX-License-Identifier: AGPL-3.0-only
"""Manifest loading, validation, caching, and spoken labels."""

import calendar
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import cast

MAX_MANIFEST_BYTES = 1024 * 1024
CACHE_TTL_SECONDS = 60.0


@dataclass(frozen=True)
class ManifestItem:
    id: str
    date: str
    title: str | None
    occasion: str | None
    preacher: str | None
    sermon_audio_urls: tuple[str, ...]
    sermon_duration_s: int | None
    service_audio_urls: tuple[str, ...]
    service_duration_s: int | None
    sermon_pcm_url: str | None = None
    service_pcm_url: str | None = None

    @property
    def sermon_audio_url(self) -> str | None:
        return self.sermon_audio_urls[0] if self.sermon_audio_urls else None

    @property
    def service_audio_url(self) -> str | None:
        return self.service_audio_urls[0] if self.service_audio_urls else None


@dataclass(frozen=True)
class PhoneManifest:
    church_name: str
    greeting_audio_url: str | None
    items: tuple[ManifestItem, ...]


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _duration(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and value >= 0:
        return int(value)
    return None


def origin(url: str) -> tuple[str, str] | None:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    return parsed.scheme, parsed.netloc.lower()


def locked_url(value: object, expected_origin: tuple[str, str]) -> str | None:
    url = _text(value)
    if not url or origin(url) != expected_origin:
        return None
    return url


def locked_track_urls(
    plural_value: object, singular_value: object, expected_origin: tuple[str, str]
) -> tuple[str, ...]:
    if plural_value is not None and not isinstance(plural_value, list):
        return ()
    if isinstance(plural_value, list):
        if not plural_value:
            return ()
        urls: list[str] = []
        for value in plural_value:
            url = locked_url(value, expected_origin)
            if url is None:
                return ()
            urls.append(url)
        return tuple(urls)
    singular = locked_url(singular_value, expected_origin)
    return (singular,) if singular else ()


def parse_manifest(data: bytes, manifest_url: str) -> PhoneManifest:
    expected_origin = origin(manifest_url)
    if expected_origin is None:
        raise ValueError("MANIFEST_URL must be an https URL")
    if len(data) > MAX_MANIFEST_BYTES:
        raise ValueError("manifest exceeds byte cap")
    raw = json.loads(data.decode("utf-8"))
    if not isinstance(raw, dict) or raw.get("schema") != 1:
        raise ValueError("unsupported manifest schema")
    items: list[ManifestItem] = []
    raw_items = raw.get("items", [])
    if not isinstance(raw_items, list):
        raise ValueError("manifest items must be a list")
    for position, obj in enumerate(raw_items):
        if not isinstance(obj, dict):
            continue
        sermon_urls = locked_track_urls(
            obj.get("sermon_audio_urls"), obj.get("sermon_audio_url"), expected_origin
        )
        service_urls = locked_track_urls(
            obj.get("service_audio_urls"), obj.get("service_audio_url"), expected_origin
        )
        if not sermon_urls and not service_urls:
            continue
        item_id = _text(obj.get("id")) or f"item-{position}"
        item_date = _text(obj.get("date")) or ""
        items.append(
            ManifestItem(
                id=item_id,
                date=item_date,
                title=_text(obj.get("title")),
                occasion=_text(obj.get("occasion")),
                preacher=_text(obj.get("preacher")),
                sermon_audio_urls=sermon_urls,
                sermon_duration_s=_duration(obj.get("sermon_duration_s")),
                service_audio_urls=service_urls,
                service_duration_s=_duration(obj.get("service_duration_s")),
                sermon_pcm_url=locked_url(obj.get("sermon_pcm_url"), expected_origin),
                service_pcm_url=locked_url(obj.get("service_pcm_url"), expected_origin),
            )
        )
    return PhoneManifest(
        church_name=_text(raw.get("church_name")) or "the church",
        greeting_audio_url=locked_url(raw.get("greeting_audio_url"), expected_origin),
        items=tuple(items),
    )


def fetch_bytes(url: str, byte_cap: int = MAX_MANIFEST_BYTES) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "georg-dial-a-sermon/1"})
    with urllib.request.urlopen(request, timeout=4) as response:
        limited = cast(bytes, response.read(byte_cap + 1))
    if len(limited) > byte_cap:
        raise ValueError("manifest exceeds byte cap")
    return limited


class ManifestCache:
    def __init__(self, manifest_url: str, fetcher: Callable[[str], bytes] = fetch_bytes) -> None:
        self.manifest_url = manifest_url
        self.fetcher = fetcher
        self._expires_at = 0.0
        self._manifest: PhoneManifest | None = None

    def get(self) -> PhoneManifest | None:
        now = time.monotonic()
        if self._manifest is not None and now < self._expires_at:
            return self._manifest
        try:
            manifest = parse_manifest(self.fetcher(self.manifest_url), self.manifest_url)
        except (OSError, ValueError, TypeError, json.JSONDecodeError, urllib.error.URLError):
            return None
        if not manifest.items:
            return None
        self._manifest = manifest
        self._expires_at = now + CACHE_TTL_SECONDS
        return manifest


def _spoken_date(iso_date: str, today: date | None = None) -> str:
    try:
        parsed = date.fromisoformat(iso_date)
    except ValueError:
        return iso_date
    now = today or datetime.now(UTC).date()
    month = calendar.month_name[parsed.month]
    if parsed.year == now.year:
        return f"{month} {parsed.day}"
    return f"{month} {parsed.day}, {parsed.year}"


def title_mentions_date(title: str, iso_date: str, spoken_date: str) -> bool:
    folded = title.casefold()
    if spoken_date.casefold() in folded or iso_date.casefold() in folded:
        return True
    try:
        parsed = date.fromisoformat(iso_date)
    except ValueError:
        return False
    variants = {
        f"{parsed.month}/{parsed.day}",
        f"{parsed.month}/{parsed.day}/{parsed.year}",
        f"{parsed.month:02}/{parsed.day:02}/{parsed.year}",
    }
    return any(variant.casefold() in folded for variant in variants)


def spoken_label(item: ManifestItem, today: date | None = None) -> str:
    spoken_date = _spoken_date(item.date, today)
    if item.title:
        if title_mentions_date(item.title, item.date, spoken_date):
            return item.title
        return f"{item.title}, from {spoken_date}"
    if item.occasion:
        return f"{item.occasion}, {spoken_date}"
    return f"from {spoken_date}"
