# SPDX-License-Identifier: AGPL-3.0-only
"""Manifest parsing, origin locking, caching, and spoken-label tests."""

import json
from datetime import date

import pytest

from georg.dial_a_sermon.manifest import (
    ManifestCache,
    parse_manifest,
    spoken_label,
)

ORIGIN = "https://archive.example.org"


def manifest_payload() -> dict[str, object]:
    return {
        "schema": 1,
        "church_name": "Example Lutheran Church",
        "generated_at": "2026-12-26T16:35:00Z",
        "greeting_audio_url": f"{ORIGIN}/assets/greeting.mp3",
        "items": [
            {
                "id": "2026-12-24-christmas-eve",
                "date": "2026-12-24",
                "title": "Christmas Eve",
                "occasion": "Christmas Eve",
                "preacher": "Rev. Example",
                "sermon_audio_url": f"{ORIGIN}/assets/media/sermon.mp3",
                "sermon_duration_s": 1065,
                "service_audio_url": f"{ORIGIN}/assets/media/service.mp3",
                "service_duration_s": 3920,
            }
        ],
    }


def test_parse_manifest_locks_play_urls_to_manifest_origin() -> None:
    payload = manifest_payload()
    assert isinstance(payload["items"], list)
    first = payload["items"][0]
    assert isinstance(first, dict)
    first["sermon_audio_url"] = "https://evil.example.net/sermon.mp3"
    first["service_audio_url"] = "http://archive.example.org/service.mp3"
    payload["greeting_audio_url"] = "https://evil.example.net/greeting.mp3"

    manifest = parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")
    assert manifest.items == ()
    assert manifest.greeting_audio_url is None


def test_parse_manifest_keeps_same_origin_urls() -> None:
    manifest = parse_manifest(
        json.dumps(manifest_payload()).encode(), f"{ORIGIN}/phone/manifest.json"
    )
    assert manifest.church_name == "Example Lutheran Church"
    assert manifest.greeting_audio_url == f"{ORIGIN}/assets/greeting.mp3"
    assert manifest.items[0].sermon_audio_url == f"{ORIGIN}/assets/media/sermon.mp3"


def test_parse_manifest_rejects_non_https_manifest_url() -> None:
    with pytest.raises(ValueError, match="https"):
        parse_manifest(json.dumps(manifest_payload()).encode(), "http://archive.example.org/x.json")


def test_manifest_cache_uses_ttl_and_survives_fetch_failure() -> None:
    calls = 0

    def fetcher(url: str) -> bytes:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("unreachable")
        return json.dumps(manifest_payload()).encode()

    cache = ManifestCache(f"{ORIGIN}/phone/manifest.json", fetcher)
    assert cache.get() is not None
    assert cache.get() is not None
    assert calls == 1
    cache._expires_at = 0
    assert cache.get() is None


def test_manifest_cache_empty_manifest_is_gracefully_unavailable() -> None:
    payload = manifest_payload()
    payload["items"] = []
    cache = ManifestCache(f"{ORIGIN}/phone/manifest.json", lambda url: json.dumps(payload).encode())
    assert cache.get() is None


def test_spoken_label_untitled_with_occasion() -> None:
    manifest = parse_manifest(
        json.dumps(manifest_payload()).encode(), f"{ORIGIN}/phone/manifest.json"
    )
    item = manifest.items[0]
    object.__setattr__(item, "title", None)
    assert spoken_label(item, today=date(2026, 12, 26)) == "Christmas Eve, December 24"


def test_spoken_label_untitled_without_occasion_never_says_untitled() -> None:
    manifest = parse_manifest(
        json.dumps(manifest_payload()).encode(), f"{ORIGIN}/phone/manifest.json"
    )
    item = manifest.items[0]
    object.__setattr__(item, "title", None)
    object.__setattr__(item, "occasion", None)
    label = spoken_label(item, today=date(2026, 12, 26))
    assert label == "from December 24"
    assert "Untitled" not in label
    assert "None" not in label


def test_spoken_label_includes_year_for_other_years_and_avoids_date_repeat() -> None:
    manifest = parse_manifest(
        json.dumps(manifest_payload()).encode(), f"{ORIGIN}/phone/manifest.json"
    )
    item = manifest.items[0]
    assert spoken_label(item, today=date(2027, 1, 1)) == "Christmas Eve, from December 24, 2026"
    object.__setattr__(item, "title", "Christmas Eve December 24, 2026")
    assert spoken_label(item, today=date(2027, 1, 1)) == "Christmas Eve December 24, 2026"


def test_spoken_label_avoids_numeric_date_repeat() -> None:
    manifest = parse_manifest(
        json.dumps(manifest_payload()).encode(), f"{ORIGIN}/phone/manifest.json"
    )
    item = manifest.items[0]
    object.__setattr__(item, "title", "Christmas Eve 12/24")
    assert spoken_label(item, today=date(2026, 12, 26)) == "Christmas Eve 12/24"


def test_parse_manifest_enforces_byte_cap() -> None:
    with pytest.raises(ValueError, match="byte cap"):
        parse_manifest(b"x" * (1024 * 1024 + 1), f"{ORIGIN}/phone/manifest.json")


def test_malformed_track_url_is_ignored_without_discarding_catalog() -> None:
    payload = manifest_payload()
    assert isinstance(payload["items"], list)
    first = payload["items"][0]
    assert isinstance(first, dict)
    first["sermon_audio_url"] = "https://[unterminated/sermon.mp3"
    manifest = parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")
    assert len(manifest.items) == 1
    assert manifest.items[0].sermon_audio_url is None
    assert manifest.items[0].service_audio_url == f"{ORIGIN}/assets/media/service.mp3"


def test_multi_chunk_manifest_uses_ordered_plural_urls() -> None:
    payload = manifest_payload()
    assert isinstance(payload["items"], list)
    first = payload["items"][0]
    assert isinstance(first, dict)
    first["sermon_audio_urls"] = [
        f"{ORIGIN}/assets/media/sermon-1.mp3",
        f"{ORIGIN}/assets/media/sermon-2.mp3",
    ]
    first["sermon_audio_url"] = f"{ORIGIN}/assets/media/ignored-fallback.mp3"
    manifest = parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")
    assert manifest.items[0].sermon_audio_urls == (
        f"{ORIGIN}/assets/media/sermon-1.mp3",
        f"{ORIGIN}/assets/media/sermon-2.mp3",
    )


def test_single_url_fallback_remains_backwards_compatible() -> None:
    manifest = parse_manifest(
        json.dumps(manifest_payload()).encode(), f"{ORIGIN}/phone/manifest.json"
    )
    assert manifest.items[0].sermon_audio_urls == (f"{ORIGIN}/assets/media/sermon.mp3",)
    assert manifest.items[0].service_audio_urls == (f"{ORIGIN}/assets/media/service.mp3",)


def test_any_off_origin_chunk_rejects_entire_track() -> None:
    payload = manifest_payload()
    assert isinstance(payload["items"], list)
    first = payload["items"][0]
    assert isinstance(first, dict)
    first["sermon_audio_urls"] = [
        f"{ORIGIN}/assets/media/sermon-1.mp3",
        "https://evil.example.net/sermon-2.mp3",
    ]
    manifest = parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")
    assert manifest.items[0].sermon_audio_urls == ()
    assert manifest.items[0].service_audio_urls == (f"{ORIGIN}/assets/media/service.mp3",)


def test_null_plural_falls_back_but_empty_plural_is_unavailable() -> None:
    payload = manifest_payload()
    assert isinstance(payload["items"], list)
    first = payload["items"][0]
    assert isinstance(first, dict)
    first["sermon_audio_urls"] = None
    first["service_audio_urls"] = []
    manifest = parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")
    assert manifest.items[0].sermon_audio_urls == (f"{ORIGIN}/assets/media/sermon.mp3",)
    assert manifest.items[0].service_audio_urls == ()


def test_malformed_plural_type_rejects_track_instead_of_using_fallback() -> None:
    payload = manifest_payload()
    assert isinstance(payload["items"], list)
    first = payload["items"][0]
    assert isinstance(first, dict)
    first["sermon_audio_urls"] = f"{ORIGIN}/assets/media/not-a-list.mp3"
    manifest = parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")
    assert manifest.items[0].sermon_audio_urls == ()
    assert manifest.items[0].service_audio_urls == (f"{ORIGIN}/assets/media/service.mp3",)


def test_optional_pcm_urls_are_parsed_and_origin_locked() -> None:
    payload = manifest_payload()
    payload["items"][0]["sermon_pcm_url"] = f"{ORIGIN}/sermon.pcm"
    payload["items"][0]["service_pcm_url"] = f"{ORIGIN}/service.pcm"
    manifest = parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")
    assert manifest.items[0].sermon_pcm_url == f"{ORIGIN}/sermon.pcm"
    assert manifest.items[0].service_pcm_url == f"{ORIGIN}/service.pcm"

    payload["items"][0]["sermon_pcm_url"] = "https://evil.example.org/sermon.pcm"
    payload["items"][0]["service_pcm_url"] = "http://archive.example.org/service.pcm"
    manifest = parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")
    assert manifest.items[0].sermon_pcm_url is None
    assert manifest.items[0].service_pcm_url is None
