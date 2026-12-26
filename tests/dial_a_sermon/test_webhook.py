# SPDX-License-Identifier: AGPL-3.0-only
"""Twilio and Plivo XML state-machine tests."""

import json
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import UTC, datetime

from georg.dial_a_sermon.manifest import parse_manifest
from georg.dial_a_sermon.webhook import handle_webhook

ORIGIN = "https://archive.example.org"
BASE = "https://phone.example.org/twilio"


def sample_manifest() -> object:
    year = datetime.now(UTC).date().year
    items = []
    for day in range(24, 18, -1):
        item: dict[str, object] = {
            "id": f"{year}-12-{day}",
            "date": f"{year}-12-{day}",
            "title": None if day in {22, 20} else f"Service {day}",
            "occasion": "Advent" if day == 22 else None,
            "sermon_audio_url": f"{ORIGIN}/media/sermon-{day}.mp3" if day != 21 else None,
            "service_audio_url": f"{ORIGIN}/media/service-{day}.mp3" if day != 20 else None,
        }
        items.append(item)
    payload = {
        "schema": 1,
        "church_name": "Example Lutheran Church",
        "greeting_audio_url": f"{ORIGIN}/greeting.mp3",
        "items": items,
    }
    return parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")


def xml(provider: str, params: dict[str, str] | None = None) -> ET.Element:
    manifest = sample_manifest()
    body = handle_webhook(provider, BASE, manifest, params or {})  # type: ignore[arg-type]
    return ET.fromstring(body)


def text(root: ET.Element) -> str:
    return " ".join(part.strip() for part in root.itertext() if part.strip())


def query_of(url: str) -> dict[str, str]:
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))


def test_twilio_main_menu_greeting_prompts_and_zero_button_fallback() -> None:
    root = xml("twilio")
    assert root.tag == "Response"
    gather = root.find("Gather")
    assert gather is not None
    assert gather.find("Play") is not None
    assert gather.find("Play").text == f"{ORIGIN}/greeting.mp3"  # type: ignore[union-attr]
    spoken = text(gather)
    assert "Press 1 for the latest sermon" in spoken
    assert "Press 2 for the latest full worship service" in spoken
    assert "Press 3 to hear older sermons and services" in spoken
    redirect = root.find("Redirect")
    assert redirect is not None and redirect.text
    assert query_of(redirect.text) == {"route": "play", "idx": "0", "kind": "sermon"}


def test_plivo_uses_getdigits_speak_and_play() -> None:
    root = xml("plivo")
    assert root.find("GetDigits") is not None
    assert root.find("GetDigits/Speak") is not None
    assert root.find("GetDigits/Play") is not None
    assert root.find("Gather") is None
    assert root.find("Say") is None


def test_main_menu_digit_three_enters_browse_and_pagination_prompts() -> None:
    root = xml("twilio", {"route": "menu", "Digits": "3"})
    gather = root.find("Gather")
    assert gather is not None
    spoken = text(gather)
    assert "Press 1 for Service 24" in spoken
    assert "Press 3 for Advent" in spoken
    assert "Press 9 for older sermons and services" in spoken
    assert "Press 0 for the main menu" in spoken


def test_browse_older_page_has_newer_control() -> None:
    root = xml("twilio", {"route": "browse", "page": "1"})
    spoken = text(root)
    assert "Press 2 for from December 20" in spoken
    assert "Press 7 for newer sermons and services" in spoken
    assert "Press 9" not in spoken


def test_browse_selection_with_both_tracks_offers_choice_and_timeout_defaults_to_sermon() -> None:
    root = xml("twilio", {"route": "browse", "page": "0", "Digits": "1"})
    spoken = text(root)
    assert "press 1 for the sermon" in spoken
    assert "Press 2 for the full worship service" in spoken
    redirect = root.find("Redirect")
    assert redirect is not None and redirect.text
    assert query_of(redirect.text)["kind"] == "sermon"


def test_browse_service_only_item_plays_immediately() -> None:
    root = xml("twilio", {"route": "browse", "page": "1", "Digits": "1"})
    gather = root.find("Gather")
    assert gather is not None
    assert gather.find("Play") is not None
    assert gather.find("Play").text == f"{ORIGIN}/media/service-21.mp3"  # type: ignore[union-attr]


def test_browse_sermon_only_untitled_item_plays_immediately_without_untitled() -> None:
    root = xml("twilio", {"route": "browse", "page": "1", "Digits": "2"})
    spoken = text(root)
    assert "from December 20" in spoken
    assert "Untitled" not in spoken
    assert "None" not in spoken
    gather = root.find("Gather")
    assert gather is not None
    assert gather.find("Play") is not None
    assert gather.find("Play").text == f"{ORIGIN}/media/sermon-20.mp3"  # type: ignore[union-attr]


def test_playback_gather_allows_zero_to_menu_and_post_playback_options() -> None:
    root = xml("twilio", {"route": "play", "idx": "0", "kind": "sermon"})
    gather = root.find("Gather")
    assert gather is not None
    assert gather.attrib["numDigits"] == "1"
    assert query_of(gather.attrib["action"])["route"] == "playkey"
    assert gather.find("Play") is not None
    menu = xml("twilio", {"route": "playkey", "idx": "0", "kind": "sermon", "Digits": "0"})
    assert "Press 1 for the latest sermon" in text(menu)

    post = xml("twilio", {"route": "post", "idx": "0", "kind": "sermon"})
    spoken = text(post)
    assert "Press 1 to hear it again" in spoken
    assert "Press 2 to hear the full worship service" in spoken
    assert "Press 0 for the main menu" in spoken


def test_item_key_two_plays_service() -> None:
    root = xml("twilio", {"route": "item", "idx": "0", "Digits": "2"})
    gather = root.find("Gather")
    assert gather is not None
    assert gather.find("Play") is not None
    assert gather.find("Play").text == f"{ORIGIN}/media/service-24.mp3"  # type: ignore[union-attr]


def test_manifest_failure_returns_spoken_fallback() -> None:
    body = handle_webhook("twilio", BASE, None, {})  # type: ignore[arg-type]
    root = ET.fromstring(body)
    assert "unavailable" in text(root)
    assert root.find("Play") is None


def test_browse_numeric_older_newer_and_menu_keys() -> None:
    older = xml("twilio", {"route": "browse", "page": "0", "Digits": "9"})
    action = older.find("Gather").attrib["action"]  # type: ignore[union-attr]
    assert query_of(action)["page"] == "1"

    newer = xml("twilio", {"route": "browse", "page": "1", "Digits": "7"})
    action = newer.find("Gather").attrib["action"]  # type: ignore[union-attr]
    assert query_of(action)["page"] == "0"

    menu = xml("twilio", {"route": "browse", "page": "1", "Digits": "0"})
    assert "Press 1 for the latest sermon" in text(menu)

    third = xml("twilio", {"route": "browse", "page": "1", "Digits": "3"})
    assert "press 1 for the sermon" in text(third)


def test_unavailable_track_choice_does_not_play_the_other_track() -> None:
    root = xml("twilio", {"route": "item", "idx": "4", "Digits": "2"})
    assert "That choice is not available" in text(root)
    assert root.find("Gather/Play") is None

    post = xml("twilio", {"route": "post", "idx": "4", "kind": "sermon", "Digits": "2"})
    assert "That choice is not available" in text(post)
    assert post.find("Gather/Play") is None


def test_post_playback_timeout_hangs_up_instead_of_replaying() -> None:
    root = xml("twilio", {"route": "post", "idx": "0", "kind": "sermon"})
    assert root.find("Hangup") is not None
    redirect = root.find("Redirect")
    assert redirect is None


def chunked_xml(provider: str) -> ET.Element:
    payload = {
        "schema": 1,
        "church_name": "Example Lutheran Church",
        "items": [
            {
                "id": "chunked",
                "date": "2026-12-24",
                "sermon_audio_urls": [
                    f"{ORIGIN}/media/chunk-1.mp3",
                    f"{ORIGIN}/media/chunk-2.mp3",
                    f"{ORIGIN}/media/chunk-3.mp3",
                ],
            }
        ],
    }
    manifest = parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")
    body = handle_webhook(provider, BASE, manifest, {"route": "play", "idx": "0", "kind": "sermon"})  # type: ignore[arg-type]
    return ET.fromstring(body)


def test_twilio_playback_emits_consecutive_ordered_chunk_plays() -> None:
    root = chunked_xml("twilio")
    gather = root.find("Gather")
    assert gather is not None
    plays = gather.findall("Play")
    assert [play.text for play in plays] == [
        f"{ORIGIN}/media/chunk-1.mp3",
        f"{ORIGIN}/media/chunk-2.mp3",
        f"{ORIGIN}/media/chunk-3.mp3",
    ]


def test_plivo_playback_emits_consecutive_ordered_chunk_plays() -> None:
    root = chunked_xml("plivo")
    gather = root.find("GetDigits")
    assert gather is not None
    plays = gather.findall("Play")
    assert [play.text for play in plays] == [
        f"{ORIGIN}/media/chunk-1.mp3",
        f"{ORIGIN}/media/chunk-2.mp3",
        f"{ORIGIN}/media/chunk-3.mp3",
    ]
