# SPDX-License-Identifier: AGPL-3.0-only
"""Stateless Dial-a-Sermon DTMF application and dual XML renderers."""

import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from .manifest import ManifestItem, PhoneManifest, spoken_label

Provider = Literal["twilio", "plivo", "telnyx"]
PAGE_SIZE = 3
StreamUrlBuilder = Callable[[ManifestItem, str], str | None]


@dataclass(frozen=True)
class VoiceRenderer:
    provider: Provider
    stream_url_builder: StreamUrlBuilder | None = None

    def response(self) -> ET.Element:
        return ET.Element("Response")

    def say(self, parent: ET.Element, text: str) -> None:
        verb = "Say" if self.provider in {"twilio", "telnyx"} else "Speak"
        ET.SubElement(parent, verb).text = text

    def play(self, parent: ET.Element, url: str) -> None:
        ET.SubElement(parent, "Play").text = url

    def redirect(self, parent: ET.Element, url: str) -> None:
        ET.SubElement(parent, "Redirect", {"method": "POST"}).text = url

    def hangup(self, parent: ET.Element) -> None:
        ET.SubElement(parent, "Hangup")

    def gather(self, parent: ET.Element, action: str, timeout: int = 5) -> ET.Element:
        if self.provider in {"twilio", "telnyx"}:
            return ET.SubElement(
                parent,
                "Gather",
                {"action": action, "method": "POST", "numDigits": "1", "timeout": str(timeout)},
            )
        return ET.SubElement(
            parent,
            "GetDigits",
            {"action": action, "method": "POST", "numDigits": "1", "timeout": str(timeout)},
        )

    def render(self, response: ET.Element) -> str:
        return ET.tostring(response, encoding="unicode", short_empty_elements=True)


def action_url(base_url: str, **params: str | int) -> str:
    split = urllib.parse.urlsplit(base_url)
    query = urllib.parse.urlencode({key: str(value) for key, value in params.items()})
    return urllib.parse.urlunsplit((split.scheme, split.netloc, split.path, query, ""))


def digit(params: dict[str, str]) -> str | None:
    value = params.get("Digits") or params.get("digits")
    return value if value and len(value) == 1 else None


def latest_index(items: tuple[ManifestItem, ...], kind: str) -> int | None:
    key = "sermon_audio_url" if kind == "sermon" else "service_audio_url"
    for index, item in enumerate(items):
        if getattr(item, key):
            return index
    return None


def item_urls(item: ManifestItem, kind: str) -> tuple[str, ...]:
    return item.sermon_audio_urls if kind == "sermon" else item.service_audio_urls


def item_url(item: ManifestItem, kind: str) -> str | None:
    urls = item_urls(item, kind)
    return urls[0] if urls else None


def kind_name(kind: str) -> str:
    return "sermon" if kind == "sermon" else "full worship service"


def unavailable(renderer: VoiceRenderer, text: str | None = None) -> str:
    response = renderer.response()
    renderer.say(
        response,
        text or "We're sorry, the sermon line is unavailable right now. Please try again later.",
    )
    renderer.hangup(response)
    return renderer.render(response)


def invalid_choice(renderer: VoiceRenderer, base_url: str, route: str, **params: str | int) -> str:
    response = renderer.response()
    renderer.say(response, "That choice is not available.")
    renderer.redirect(response, action_url(base_url, route=route, **params))
    return renderer.render(response)


def resolve_item_index(manifest: PhoneManifest, index: int, item_id: str | None) -> int | None:
    if item_id:
        for position, item in enumerate(manifest.items):
            if item.id == item_id:
                return position
        return None
    return index if 0 <= index < len(manifest.items) else None


def playback(
    renderer: VoiceRenderer,
    base_url: str,
    manifest: PhoneManifest,
    index: int,
    kind: str,
    chunk: int = 0,
) -> str:
    if index < 0 or index >= len(manifest.items):
        return invalid_choice(renderer, base_url, "menu")
    item = manifest.items[index]
    urls = item_urls(item, kind)
    chunk = min(max(chunk, 0), len(urls) - 1) if urls else 0
    response = renderer.response()
    stream_url = (
        renderer.stream_url_builder(item, kind)
        if chunk == 0 and renderer.stream_url_builder is not None
        else None
    )
    if stream_url:
        renderer.say(
            response,
            f"Now playing the {kind_name(kind)}, {spoken_label(item)}. "
            "Press 4 to rewind thirty seconds, 6 to skip forward thirty seconds, "
            "1 to rewind five minutes, 3 to skip forward five minutes, 5 to pause or resume, "
            "or 0 to stop playback.",
        )
        if renderer.provider == "twilio":
            connect = ET.SubElement(response, "Connect")
            ET.SubElement(connect, "Stream", {"url": stream_url})
        elif renderer.provider == "telnyx":
            connect = ET.SubElement(response, "Connect")
            ET.SubElement(
                connect,
                "Stream",
                {
                    "url": stream_url,
                    "bidirectionalMode": "rtp",
                    "bidirectionalCodec": "PCMU",
                    "bidirectionalSamplingRate": "8000",
                },
            )
        else:
            ET.SubElement(
                response,
                "Stream",
                {
                    "bidirectional": "true",
                    "contentType": "audio/x-l16;rate=16000",
                    "keepCallAlive": "true",
                },
            ).text = stream_url
        renderer.redirect(
            response, action_url(base_url, route="post", idx=index, kind=kind, item_id=item.id)
        )
        return renderer.render(response)
    if not urls:
        return invalid_choice(renderer, base_url, "item", idx=index)
    gather = renderer.gather(
        response,
        action_url(
            base_url, route="play_input", idx=index, kind=kind, chunk=chunk, item_id=item.id
        ),
        timeout=1,
    )
    if chunk == 0:
        renderer.say(
            gather,
            f"Now playing the {kind_name(kind)}, {spoken_label(item)}. "
            "Press 4 to go back, 6 to skip forward, 5 to restart, or 0 for the main menu.",
        )
    renderer.play(gather, urls[chunk])
    if chunk + 1 < len(urls):
        renderer.redirect(
            response,
            action_url(
                base_url, route="play", idx=index, kind=kind, chunk=chunk + 1, item_id=item.id
            ),
        )
    else:
        renderer.redirect(
            response, action_url(base_url, route="post", idx=index, kind=kind, item_id=item.id)
        )
    return renderer.render(response)


def menu_response(
    renderer: VoiceRenderer,
    base_url: str,
    manifest: PhoneManifest,
) -> str:
    response = renderer.response()
    gather = renderer.gather(response, action_url(base_url, route="menu"))
    if manifest.greeting_audio_url:
        renderer.play(gather, manifest.greeting_audio_url)
    else:
        renderer.say(gather, f"Welcome to {manifest.church_name} Dial a Sermon.")
    sermon_index = latest_index(manifest.items, "sermon")
    service_index = latest_index(manifest.items, "service")
    if sermon_index is not None:
        label = spoken_label(manifest.items[sermon_index])
        renderer.say(gather, f"Press 1 for the latest sermon, {label}.")
    if service_index is not None:
        label = spoken_label(manifest.items[service_index])
        renderer.say(gather, f"Press 2 for the latest full worship service, {label}.")
    renderer.say(gather, "Press 3 to hear older sermons and services.")
    fallback_index = sermon_index if sermon_index is not None else service_index
    if fallback_index is not None:
        fallback_kind = "sermon" if sermon_index is not None else "service"
        renderer.redirect(
            response,
            action_url(base_url, route="play", idx=fallback_index, kind=fallback_kind),
        )
    else:
        renderer.say(response, "No sermons are currently available.")
        renderer.hangup(response)
    return renderer.render(response)


def browse_response(
    renderer: VoiceRenderer,
    base_url: str,
    manifest: PhoneManifest,
    page: int,
) -> str:
    items = manifest.items
    if page < 0 or page * PAGE_SIZE >= len(items):
        page = 0
    response = renderer.response()
    gather = renderer.gather(response, action_url(base_url, route="browse", page=page))
    start = page * PAGE_SIZE
    visible = items[start : start + PAGE_SIZE]
    for offset, item in enumerate(visible, start=1):
        kinds = []
        if item.sermon_audio_url:
            kinds.append("sermon")
        if item.service_audio_url:
            kinds.append("service")
        renderer.say(gather, f"Press {offset} for {spoken_label(item)}, {' and '.join(kinds)}.")
    if start + PAGE_SIZE < len(items):
        renderer.say(gather, "Press 9 for older sermons and services.")
    if page > 0:
        renderer.say(gather, "Press 7 for newer sermons and services.")
    renderer.say(gather, "Press 0 for the main menu.")
    renderer.redirect(response, action_url(base_url, route="menu"))
    return renderer.render(response)


def item_response(
    renderer: VoiceRenderer,
    base_url: str,
    manifest: PhoneManifest,
    index: int,
) -> str:
    if index < 0 or index >= len(manifest.items):
        return invalid_choice(renderer, base_url, "browse", page=0)
    item = manifest.items[index]
    if item.sermon_audio_url and not item.service_audio_url:
        return playback(renderer, base_url, manifest, index, "sermon")
    if item.service_audio_url and not item.sermon_audio_url:
        return playback(renderer, base_url, manifest, index, "service")
    response = renderer.response()
    gather = renderer.gather(response, action_url(base_url, route="item", idx=index))
    renderer.say(gather, f"For {spoken_label(item)}, press 1 for the sermon.")
    renderer.say(gather, "Press 2 for the full worship service. Press 0 for the main menu.")
    renderer.redirect(response, action_url(base_url, route="play", idx=index, kind="sermon"))
    return renderer.render(response)


def post_response(
    renderer: VoiceRenderer,
    base_url: str,
    manifest: PhoneManifest,
    index: int,
    kind: str,
) -> str:
    if index < 0 or index >= len(manifest.items):
        return invalid_choice(renderer, base_url, "menu")
    item = manifest.items[index]
    other_kind = "service" if kind == "sermon" else "sermon"
    has_other = item_url(item, other_kind) is not None
    response = renderer.response()
    gather = renderer.gather(
        response, action_url(base_url, route="post", idx=index, kind=kind, item_id=item.id)
    )
    renderer.say(gather, "Press 1 to hear it again.")
    if has_other:
        renderer.say(gather, f"Press 2 to hear the {kind_name(other_kind)}.")
    renderer.say(gather, "Press 0 for the main menu.")
    renderer.hangup(response)
    return renderer.render(response)


def _int_param(params: dict[str, str], name: str, default: int = 0) -> int:
    try:
        return int(params.get(name, str(default)))
    except ValueError:
        return default


def handle_dtmf(
    renderer: VoiceRenderer,
    base_url: str,
    manifest: PhoneManifest,
    params: dict[str, str],
) -> str | None:
    route = params.get("route", "menu")
    index = _int_param(params, "idx")
    page = _int_param(params, "page")
    kind = params.get("kind", "sermon")
    if route in {"play", "play_input", "post"}:
        resolved = resolve_item_index(manifest, index, params.get("item_id"))
        if resolved is None:
            return invalid_choice(renderer, base_url, "menu")
        index = resolved
    key = digit(params)
    if key is None:
        if route == "play_input" and 0 <= index < len(manifest.items):
            urls = item_urls(manifest.items[index], kind)
            if urls:
                chunk = min(max(_int_param(params, "chunk"), 0), len(urls) - 1)
                if chunk + 1 < len(urls):
                    return playback(renderer, base_url, manifest, index, kind, chunk + 1)
                return post_response(renderer, base_url, manifest, index, kind)
        return None
    if route == "menu":
        if key == "1":
            found = latest_index(manifest.items, "sermon")
            if found is not None:
                return playback(renderer, base_url, manifest, found, "sermon")
        elif key == "2":
            found = latest_index(manifest.items, "service")
            if found is not None:
                return playback(renderer, base_url, manifest, found, "service")
        elif key == "3":
            return browse_response(renderer, base_url, manifest, 0)
        return invalid_choice(renderer, base_url, "menu")
    if route == "browse":
        if key == "0":
            return menu_response(renderer, base_url, manifest)
        if key == "9" and (page + 1) * PAGE_SIZE < len(manifest.items):
            return browse_response(renderer, base_url, manifest, page + 1)
        if key == "7" and page > 0:
            return browse_response(renderer, base_url, manifest, page - 1)
        if key in "123":
            selected = page * PAGE_SIZE + int(key) - 1
            if selected < len(manifest.items):
                return item_response(renderer, base_url, manifest, selected)
        return invalid_choice(renderer, base_url, "browse", page=page)
    if route == "item":
        if key == "0":
            return menu_response(renderer, base_url, manifest)
        if key == "1" and 0 <= index < len(manifest.items):
            if item_url(manifest.items[index], "sermon"):
                return playback(renderer, base_url, manifest, index, "sermon")
        elif (
            key == "2"
            and 0 <= index < len(manifest.items)
            and item_url(manifest.items[index], "service")
        ):
            return playback(renderer, base_url, manifest, index, "service")
        return invalid_choice(renderer, base_url, "item", idx=index)
    if route == "play_input":
        if key == "0":
            return menu_response(renderer, base_url, manifest)
        if not (0 <= index < len(manifest.items)):
            return invalid_choice(renderer, base_url, "menu")
        urls = item_urls(manifest.items[index], kind)
        if not urls:
            return invalid_choice(renderer, base_url, "item", idx=index)
        chunk = min(max(_int_param(params, "chunk"), 0), len(urls) - 1)
        if key == "4":
            chunk = max(0, chunk - 1)
        elif key == "6":
            if chunk + 1 >= len(urls):
                return post_response(renderer, base_url, manifest, index, kind)
            chunk += 1
        return playback(renderer, base_url, manifest, index, kind, chunk)
    if route == "post":
        if key == "0":
            return menu_response(renderer, base_url, manifest)
        if key == "1":
            return playback(renderer, base_url, manifest, index, kind)
        if key == "2" and 0 <= index < len(manifest.items):
            other = "service" if kind == "sermon" else "sermon"
            if item_url(manifest.items[index], other):
                return playback(renderer, base_url, manifest, index, other)
        return invalid_choice(renderer, base_url, "post", idx=index, kind=kind)
    return invalid_choice(renderer, base_url, "menu")


def handle_webhook(
    provider: Provider,
    base_url: str,
    manifest: PhoneManifest | None,
    params: dict[str, str],
    stream_url_builder: StreamUrlBuilder | None = None,
) -> str:
    renderer = VoiceRenderer(provider, stream_url_builder)
    if manifest is None:
        return unavailable(renderer)
    handled = handle_dtmf(renderer, base_url, manifest, params)
    if handled is not None:
        return handled
    route = params.get("route", "menu")
    if route == "browse":
        return browse_response(renderer, base_url, manifest, _int_param(params, "page"))
    if route == "item":
        return item_response(renderer, base_url, manifest, _int_param(params, "idx"))
    if route == "play":
        index = resolve_item_index(manifest, _int_param(params, "idx"), params.get("item_id"))
        if index is None:
            return invalid_choice(renderer, base_url, "menu")
        return playback(
            renderer,
            base_url,
            manifest,
            index,
            params.get("kind", "sermon"),
            _int_param(params, "chunk"),
        )
    if route == "post":
        index = resolve_item_index(manifest, _int_param(params, "idx"), params.get("item_id"))
        if index is None:
            return invalid_choice(renderer, base_url, "menu")
        return post_response(
            renderer,
            base_url,
            manifest,
            index,
            params.get("kind", "sermon"),
        )
    return menu_response(renderer, base_url, manifest)
