# SPDX-License-Identifier: AGPL-3.0-only
"""Multi-tenant stdlib asyncio Dial-a-Sermon PCM streamer."""

import argparse
import asyncio
import base64
import contextlib
import hashlib
import hmac
import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast

from .manifest import ManifestCache, ManifestItem, fetch_bytes, origin
from .pcm import PCM_FETCH_BYTES, PCM_FRAME_BYTES, pcm16k_to_mulaw8k, seek_offset
from .signatures import verify_request, verify_telnyx_signature
from .webhook import Provider, handle_webhook

TOKEN_TTL_SECONDS = 15 * 60
MAX_HTTP_HEADER_BYTES = 65_536
MAX_HTTP_BODY_BYTES = 1024 * 1024
HTTP_IO_TIMEOUT_SECONDS = 10
MAX_WS_PAYLOAD_BYTES = 65_536
SINGLE_TENANT_WS_SLUG = "default"
XML_CONTENT_TYPE = "application/xml; charset=utf-8"
PCM_PROBE_TTL_SECONDS = 60.0
PCM_PROBE_CACHE_MAX_ENTRIES = 1024
RangeFetcher = Callable[[str, int, int], bytes]

_STATUS_TEXT = {
    200: "OK",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    500: "Internal Server Error",
}


@dataclass(frozen=True)
class TenantConfig:
    slug: str
    manifest_url: str
    provider: Provider
    auth_token: str
    stream_token_secret: str | None = None

    @property
    def stream_token_key(self) -> str:
        return self.stream_token_secret or self.auth_token


@dataclass(frozen=True)
class StreamServerConfig:
    tenants: dict[str, TenantConfig]
    stream_public_base_url: str | None
    host: str = "0.0.0.0"
    port: int = 8080
    token_ttl_seconds: int = TOKEN_TTL_SECONDS


def _provider(value: object) -> Provider | None:
    if value in {"twilio", "plivo", "telnyx"}:
        return value
    return None


def tenant_from_mapping(slug: str, value: object) -> TenantConfig:
    if not slug or not isinstance(value, dict):
        raise ValueError("TENANTS_JSON must map non-empty slugs to tenant objects")
    if not all(
        character.islower() or character.isdigit() or character in "-_" for character in slug
    ):
        raise ValueError(f"tenant slug {slug!r} must use lowercase letters, digits, '-' or '_'")
    if slug in {"ws", SINGLE_TENANT_WS_SLUG}:
        raise ValueError(f"tenant slug {slug!r} is reserved")
    manifest_url = value.get("manifest_url")
    auth_token = value.get("auth_token")
    stream_token_secret = value.get("stream_token_secret")
    provider = _provider(value.get("provider"))
    if not isinstance(manifest_url, str) or not manifest_url.startswith("https://"):
        raise ValueError(f"tenant {slug!r} requires an https manifest_url")
    if not isinstance(auth_token, str) or not auth_token:
        raise ValueError(f"tenant {slug!r} requires auth_token")
    if provider is None:
        raise ValueError(f"tenant {slug!r} provider must be twilio, plivo, or telnyx")
    if stream_token_secret is not None and (
        not isinstance(stream_token_secret, str) or not stream_token_secret
    ):
        raise ValueError(f"tenant {slug!r} stream_token_secret must be a non-empty string")
    return TenantConfig(slug, manifest_url, provider, auth_token, stream_token_secret)


def load_tenants(env: Mapping[str, str]) -> dict[str, TenantConfig]:
    raw = env.get("TENANTS_JSON", "").strip()
    tenants_file = env.get("TENANTS_FILE", "").strip()
    if tenants_file:
        with open(tenants_file, encoding="utf-8") as handle:
            raw = handle.read()
    if raw:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or not parsed:
            raise ValueError("tenant configuration must be a non-empty JSON object")
        tenants = {
            slug: tenant_from_mapping(slug, value)
            for slug, value in parsed.items()
            if isinstance(slug, str)
        }
        if len(tenants) != len(parsed):
            raise ValueError("tenant slugs must be strings")
        return tenants

    manifest_url = env.get("MANIFEST_URL", "")
    auth_token = env.get("AUTH_TOKEN", "")
    stream_token_secret = env.get("STREAM_TOKEN_SECRET", "") or None
    provider = _provider(env.get("PROVIDER", "twilio").lower())
    if not manifest_url or not auth_token or provider is None:
        return {}
    if not manifest_url.startswith("https://"):
        raise ValueError("MANIFEST_URL must use https")
    tenant = TenantConfig("", manifest_url, provider, auth_token, stream_token_secret)
    return {"": tenant}


def load_config(env: Mapping[str, str] = os.environ) -> StreamServerConfig:
    base = env.get("STREAM_PUBLIC_BASE_URL", "").strip() or None
    if base is not None and urllib.parse.urlsplit(base).scheme not in {"ws", "wss", "https"}:
        raise ValueError("STREAM_PUBLIC_BASE_URL must be a ws(s):// or https:// URL")
    return StreamServerConfig(
        tenants=load_tenants(env),
        stream_public_base_url=base,
        host=env.get("HOST", "0.0.0.0"),
        port=int(env.get("PORT", "8080")),
    )


def pcm_url(item: ManifestItem, kind: str) -> str | None:
    return item.sermon_pcm_url if kind == "sermon" else item.service_pcm_url


def _token_payload(provider: str, tenant_slug: str, item_id: str, kind: str) -> str:
    return json.dumps(
        {"provider": provider, "tenant": tenant_slug, "item": item_id, "kind": kind},
        sort_keys=True,
        separators=(",", ":"),
    )


def sign_stream_token(
    auth_token: str,
    provider: str,
    tenant_slug: str,
    item_id: str,
    kind: str,
    expires: int,
) -> str:
    payload = f"{expires}.{_token_payload(provider, tenant_slug, item_id, kind)}"
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def verify_stream_token(
    auth_token: str,
    provider: str,
    tenant_slug: str,
    item_id: str,
    kind: str,
    expires: int,
    token: str,
    now: float | None = None,
) -> bool:
    if expires <= int(now if now is not None else time.time()):
        return False
    expected = sign_stream_token(auth_token, provider, tenant_slug, item_id, kind, expires)
    return hmac.compare_digest(expected, token)


def _tenant_path_slug(slug: str) -> str:
    return slug or SINGLE_TENANT_WS_SLUG


def public_stream_scheme(scheme: str) -> str:
    if scheme == "https":
        return "wss"
    if scheme == "http":
        return "ws"
    return scheme


def build_stream_url(
    stream_public_base_url: str,
    provider: Provider,
    tenant: TenantConfig,
    item_id: str,
    kind: str,
    token_ttl_seconds: int = TOKEN_TTL_SECONDS,
    now: float | None = None,
) -> str:
    expires = int(now if now is not None else time.time()) + token_ttl_seconds
    token = sign_stream_token(
        tenant.stream_token_key, provider, tenant.slug, item_id, kind, expires
    )
    base = stream_public_base_url.rstrip("/")
    parts = [
        "ws",
        _tenant_path_slug(tenant.slug),
        provider,
        str(expires),
        token,
        urllib.parse.quote(item_id, safe=""),
        urllib.parse.quote(kind, safe=""),
    ]
    path = "/" + "/".join(parts)
    split = urllib.parse.urlsplit(base)
    split = split._replace(
        scheme=public_stream_scheme(split.scheme), path=path, query="", fragment=""
    )
    return urllib.parse.urlunsplit(split)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: object, fp: object, code: int, msg: str, headers: object, newurl: str
    ) -> None:
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def fetch_range(url: str, offset: int, length: int) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "Range": f"bytes={offset}-{offset + length - 1}",
            "User-Agent": "georg-dial-a-sermon-streamer/1",
        },
    )
    try:
        response_context = _NO_REDIRECT_OPENER.open(request, timeout=4)
    except urllib.error.HTTPError as error:
        if error.code == 416:
            return b""
        raise
    with response_context as response:
        if response.status == 416:
            return b""
        if response.status != 206:
            raise ValueError("PCM origin does not support HTTP range requests")
        if origin(response.geturl()) != origin(url):
            raise ValueError("PCM range response redirected off the manifest origin")
        return cast(bytes, response.read(length))


class PcmAvailabilityCache:
    """Small TTL cache for one-byte probes of manifest-origin PCM objects."""

    def __init__(
        self,
        probe: RangeFetcher,
        *,
        ttl_seconds: float = PCM_PROBE_TTL_SECONDS,
        max_entries: int = PCM_PROBE_CACHE_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0 or max_entries < 1:
            raise ValueError("PCM probe cache TTL and size must be positive")
        self.probe = probe
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.clock = clock
        self._entries: dict[str, tuple[float, bool]] = {}
        self._lock = threading.Lock()

    def available(self, url: str) -> bool:
        now = self.clock()
        cache_key = hashlib.sha256(url.encode()).hexdigest()
        with self._lock:
            cached = self._entries.get(cache_key)
            if cached is not None and now - cached[0] < self.ttl_seconds:
                return cached[1]
        try:
            available = bool(self.probe(url, 0, 1))
        except (OSError, ValueError, http.client.HTTPException, urllib.error.URLError):
            available = False
        with self._lock:
            if cache_key not in self._entries and len(self._entries) >= self.max_entries:
                oldest = next(iter(self._entries))
                del self._entries[oldest]
            self._entries[cache_key] = (now, available)
        return available


@dataclass(frozen=True)
class HttpRequest:
    method: str
    target: str
    path: str
    query: str
    headers: dict[str, str]
    body: bytes


async def read_http_request(reader: asyncio.StreamReader) -> HttpRequest | None:
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HTTP_IO_TIMEOUT_SECONDS)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
        return None
    if len(head) > MAX_HTTP_HEADER_BYTES:
        return None
    try:
        lines = head.decode("iso-8859-1").split("\r\n")
        method, target, version = lines[0].split(" ", 2)
    except (ValueError, UnicodeDecodeError):
        return None
    if not version.startswith("HTTP/1."):
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        name, separator, value = line.partition(":")
        if not separator:
            return None
        headers[name.strip().lower()] = value.strip()
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        length = 0
    if length < 0 or length > MAX_HTTP_BODY_BYTES:
        return None
    try:
        body = (
            await asyncio.wait_for(reader.readexactly(length), HTTP_IO_TIMEOUT_SECONDS)
            if length
            else b""
        )
    except (asyncio.IncompleteReadError, TimeoutError):
        return None
    split = urllib.parse.urlsplit(target)
    return HttpRequest(method.upper(), target, split.path or "/", split.query, headers, body)


def http_response(
    status: int,
    body: bytes,
    content_type: str = "text/plain; charset=utf-8",
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    reason = _STATUS_TEXT.get(status, "Status")
    headers = {
        "content-length": str(len(body)),
        "content-type": content_type,
        "connection": "close",
    }
    headers.update(extra_headers or {})
    lines = [f"HTTP/1.1 {status} {reason}", *(f"{k}: {v}" for k, v in headers.items()), "", ""]
    return "\r\n".join(lines).encode("ascii") + body


def websocket_accept(key: str) -> str:
    digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
    return base64.b64encode(digest).decode()


class WebSocket:
    """Minimal RFC 6455 server connection sufficient for telephony media streams."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self.closed = False
        self._fragment_opcode: int | None = None
        self._fragments = bytearray()

    async def accept(self, key: str) -> None:
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "upgrade: websocket\r\n"
            "connection: Upgrade\r\n"
            f"sec-websocket-accept: {websocket_accept(key)}\r\n"
            "\r\n"
        )
        self.writer.write(response.encode("ascii"))
        await self.writer.drain()

    async def send(self, opcode: int, payload: bytes = b"") -> None:
        if self.closed:
            return
        first = 0x80 | opcode
        length = len(payload)
        if length < 126:
            header = bytes((first, length))
        elif length <= 0xFFFF:
            header = bytes((first, 126)) + length.to_bytes(2, "big")
        else:
            header = bytes((first, 127)) + length.to_bytes(8, "big")
        self.writer.write(header + payload)
        await self.writer.drain()

    async def send_json(self, payload: dict[str, object]) -> None:
        await self.send(1, json.dumps(payload, separators=(",", ":")).encode())

    async def read_frame(self) -> tuple[int, bytes] | None:
        """Read one complete message or control frame, joining continuation frames."""
        while True:
            try:
                first_two = await self.reader.readexactly(2)
            except (asyncio.IncompleteReadError, ConnectionError):
                return None
            first, second = first_two
            finished = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            try:
                if length == 126:
                    length = int.from_bytes(await self.reader.readexactly(2), "big")
                elif length == 127:
                    length = int.from_bytes(await self.reader.readexactly(8), "big")
                if length > MAX_WS_PAYLOAD_BYTES:
                    await self.close(1009)
                    return None
                mask = await self.reader.readexactly(4) if masked else b""
                payload = await self.reader.readexactly(length) if length else b""
            except (asyncio.IncompleteReadError, ConnectionError):
                return None
            if not masked:
                await self.close(1002)
                return None
            payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))

            if opcode in {8, 9, 10}:
                if not finished or length > 125:
                    await self.close(1002)
                    return None
                return opcode, payload
            if opcode == 0:
                if self._fragment_opcode is None:
                    await self.close(1002)
                    return None
                self._fragments.extend(payload)
                if len(self._fragments) > MAX_WS_PAYLOAD_BYTES:
                    await self.close(1009)
                    return None
                if finished:
                    complete_opcode = self._fragment_opcode
                    complete = bytes(self._fragments)
                    self._fragment_opcode = None
                    self._fragments.clear()
                    return complete_opcode, complete
                continue
            if opcode not in {1, 2} or self._fragment_opcode is not None:
                await self.close(1002)
                return None
            if finished:
                return opcode, payload
            self._fragment_opcode = opcode
            self._fragments.extend(payload)

    async def close(self, code: int = 1000) -> None:
        if self.closed:
            return
        with contextlib.suppress(ConnectionError, RuntimeError, asyncio.IncompleteReadError):
            await self.send(8, code.to_bytes(2, "big"))
        self.closed = True
        self.writer.close()


def parse_form(data: bytes | str) -> dict[str, str]:
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    return dict(urllib.parse.parse_qsl(text, keep_blank_values=True))


def unquoted_path_parts(path: str) -> list[str]:
    return [urllib.parse.unquote(part) for part in path.strip("/").split("/") if part]


class PlaybackSession:
    """One progressive PCM stream with tape-deck DTMF controls."""

    def __init__(
        self,
        websocket: WebSocket,
        provider: Provider,
        url: str,
        range_fetcher: RangeFetcher,
        frame_interval: float = 0.02,
    ) -> None:
        self.websocket = websocket
        self.provider = provider
        self.url = url
        self.range_fetcher = range_fetcher
        self.frame_interval = frame_interval
        self.offset = 0
        self.paused = False
        self.stopped = False
        self.generation = 0
        self.stream_sid = ""
        self.provider_stream_id = ""
        self.next_frame_at: float | None = None
        self.started = asyncio.Event()

    async def clear_provider_buffer(self) -> None:
        if self.provider == "twilio":
            await self.websocket.send_json({"event": "clear", "streamSid": self.stream_sid})
        elif self.provider == "telnyx":
            await self.websocket.send_json({"event": "clear"})
        else:
            await self.websocket.send_json(
                {"event": "clearAudio", "streamId": self.provider_stream_id}
            )

    async def seek(self, seconds: int) -> None:
        self.offset = seek_offset(self.offset, seconds)
        self.generation += 1
        self.next_frame_at = None
        await self.clear_provider_buffer()

    async def handle_digit(self, digit: str) -> None:
        if digit == "4":
            await self.seek(-30)
        elif digit == "6":
            await self.seek(30)
        elif digit == "1":
            await self.seek(-300)
        elif digit == "3":
            await self.seek(300)
        elif digit == "5":
            self.paused = not self.paused
            if not self.paused:
                self.next_frame_at = None
        elif digit == "0":
            self.stopped = True
            await self.clear_provider_buffer()
            await self.websocket.close()

    async def pace_frame(self) -> None:
        if not self.frame_interval:
            return
        now = time.monotonic()
        if self.next_frame_at is None or now - self.next_frame_at > 0.5:
            self.next_frame_at = now
        deadline = self.next_frame_at
        delay = deadline - now
        if delay > 0:
            await asyncio.sleep(delay)
        if self.next_frame_at == deadline:
            self.next_frame_at = deadline + self.frame_interval

    async def send_audio_frame(self, frame: bytes) -> None:
        if self.provider in {"twilio", "telnyx"}:
            payload = base64.b64encode(pcm16k_to_mulaw8k(frame)).decode()
            message: dict[str, object] = {"event": "media", "media": {"payload": payload}}
            if self.provider == "twilio":
                message["streamSid"] = self.stream_sid
            await self.websocket.send_json(message)
        else:
            payload = base64.b64encode(frame).decode()
            await self.websocket.send_json(
                {
                    "event": "playAudio",
                    "media": {
                        "payload": payload,
                        "contentType": "audio/x-l16",
                        "sampleRate": 16000,
                    },
                }
            )

    async def pump(self) -> None:
        if self.provider in {"twilio", "telnyx"}:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.started.wait(), timeout=2)
        while not self.stopped and not self.websocket.closed:
            if self.paused:
                await asyncio.sleep(self.frame_interval)
                continue
            generation = self.generation
            start = self.offset
            try:
                block = await asyncio.to_thread(
                    self.range_fetcher, self.url, start, PCM_FETCH_BYTES
                )
            except (OSError, ValueError, http.client.HTTPException, urllib.error.URLError):
                self.stopped = True
                break
            if generation != self.generation or self.stopped:
                continue
            if not block:
                self.stopped = True
                break
            position = 0
            while (
                position + PCM_FRAME_BYTES <= len(block)
                and not self.stopped
                and not self.websocket.closed
                and generation == self.generation
            ):
                if self.paused:
                    await asyncio.sleep(self.frame_interval)
                    continue
                frame = block[position : position + PCM_FRAME_BYTES]
                await self.pace_frame()
                if generation != self.generation or self.stopped:
                    continue
                await self.send_audio_frame(frame)
                position += PCM_FRAME_BYTES
                if generation == self.generation:
                    self.offset = start + position
            if generation == self.generation and len(block) < PCM_FETCH_BYTES:
                self.stopped = True
        await self.websocket.close()

    @staticmethod
    def _digit(message: dict[str, object]) -> str | None:
        direct = message.get("digit") or message.get("Digits")
        if isinstance(direct, str) and len(direct) == 1:
            return direct
        nested = message.get("dtmf")
        if isinstance(nested, dict):
            digit = nested.get("digit") or nested.get("digits")
            if isinstance(digit, str) and len(digit) == 1:
                return digit
        return None

    async def read_events(self) -> None:
        while not self.stopped and not self.websocket.closed:
            frame = await self.websocket.read_frame()
            if frame is None:
                self.stopped = True
                break
            opcode, payload = frame
            if opcode == 8:
                self.stopped = True
                break
            if opcode == 9:
                await self.websocket.send(10, payload)
                continue
            if opcode != 1:
                continue
            try:
                parsed = json.loads(payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(parsed, dict):
                continue
            message = cast(dict[str, object], parsed)
            event = str(message.get("event") or "").lower()
            if event == "start":
                start = message.get("start")
                if isinstance(start, dict):
                    if isinstance(start.get("streamSid"), str):
                        self.stream_sid = start["streamSid"]
                    if isinstance(start.get("streamId"), str):
                        self.provider_stream_id = start["streamId"]
                    if isinstance(start.get("stream_id"), str):
                        self.provider_stream_id = start["stream_id"]
                if isinstance(message.get("streamSid"), str) and not self.stream_sid:
                    self.stream_sid = cast(str, message["streamSid"])
                if isinstance(message.get("streamId"), str) and not self.provider_stream_id:
                    self.provider_stream_id = cast(str, message["streamId"])
                if isinstance(message.get("stream_id"), str) and not self.provider_stream_id:
                    self.provider_stream_id = cast(str, message["stream_id"])
                self.started.set()
            if event in {"dtmf", "digit"}:
                digit = self._digit(message)
                if digit is not None:
                    await self.handle_digit(digit)
            if event in {"stop", "streamstop", "streamstopped"}:
                self.stopped = True
                await self.websocket.close()

    async def run(self) -> None:
        pump = asyncio.create_task(self.pump())
        reader = asyncio.create_task(self.read_events())
        done, pending = await asyncio.wait((pump, reader), return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            if not task.cancelled():
                task.result()


class DialStreamApplication:
    def __init__(
        self,
        config: StreamServerConfig,
        *,
        manifest_fetcher: Callable[[str], bytes] = fetch_bytes,
        range_fetcher: RangeFetcher = fetch_range,
        availability_probe: RangeFetcher | None = None,
        frame_interval: float = 0.02,
    ) -> None:
        self.config = config
        self.range_fetcher = range_fetcher
        self.frame_interval = frame_interval
        self.pcm_availability = PcmAvailabilityCache(availability_probe or range_fetcher)
        self.caches = {
            slug: ManifestCache(tenant.manifest_url, manifest_fetcher)
            for slug, tenant in config.tenants.items()
        }

    def route_tenant(self, path: str) -> tuple[TenantConfig, Provider] | None:
        parts = unquoted_path_parts(path)
        provider: Provider | None = None
        slug: str | None = None
        if len(parts) == 1:
            provider = _provider(parts[0])
            if provider is not None and len(self.config.tenants) == 1 and "" in self.config.tenants:
                slug = ""
        elif len(parts) == 2:
            slug = parts[0]
            provider = _provider(parts[1])
        if provider is None or slug is None:
            return None
        tenant = self.config.tenants.get(slug)
        if tenant is None or tenant.provider != provider:
            return None
        return tenant, provider

    def external_url(self, request: HttpRequest) -> str | None:
        host = request.headers.get("host")
        if not host:
            return None
        scheme = request.headers.get("x-forwarded-proto", "http").split(",", 1)[0].strip()
        if scheme not in {"http", "https"}:
            scheme = "http"
        return urllib.parse.urlunsplit((scheme, host, request.path, request.query, ""))

    def stream_builder(
        self, tenant: TenantConfig, provider: Provider
    ) -> Callable[[ManifestItem, str], str | None]:
        def build(item: ManifestItem, kind: str) -> str | None:
            url = pcm_url(item, kind)
            if (
                self.config.stream_public_base_url is None
                or url is None
                or not self.pcm_availability.available(url)
            ):
                return None
            return build_stream_url(
                self.config.stream_public_base_url,
                provider,
                tenant,
                item.id,
                kind,
                self.config.token_ttl_seconds,
            )

        return build

    async def webhook_response(self, request: HttpRequest) -> tuple[int, bytes, str]:
        if request.method not in {"GET", "POST"}:
            return 405, b"Method Not Allowed", "text/plain; charset=utf-8"
        routed = self.route_tenant(request.path)
        if routed is None:
            return 404, b"Not Found", "text/plain; charset=utf-8"
        tenant, provider = routed
        full_url = self.external_url(request)
        if full_url is None:
            return 400, b"Bad Request", "text/plain; charset=utf-8"
        form = parse_form(request.body) if request.method == "POST" else {}
        try:
            raw_body = request.body.decode("utf-8")
        except UnicodeDecodeError:
            return 403, b"Forbidden", "text/plain; charset=utf-8"
        if not verify_request(
            provider,
            tenant.auth_token,
            full_url,
            form,
            request.headers,
            request.method,
            raw_body,
        ):
            return 403, b"Forbidden", "text/plain; charset=utf-8"
        cache = self.caches[tenant.slug]
        manifest = await asyncio.to_thread(cache.get)
        query = parse_form(request.query)
        params = query | form
        split = urllib.parse.urlsplit(full_url)
        base_url = urllib.parse.urlunsplit((split.scheme, split.netloc, split.path, "", ""))
        xml = await asyncio.to_thread(
            handle_webhook,
            provider,
            base_url,
            manifest,
            params,
            self.stream_builder(tenant, provider),
        )
        return 200, xml.encode(), XML_CONTENT_TYPE

    def upgrade_stream_url(self, request: HttpRequest) -> str | None:
        if self.config.stream_public_base_url is None:
            return None
        base = urllib.parse.urlsplit(self.config.stream_public_base_url)
        target = urllib.parse.urlsplit(request.target)
        path = target.path or request.path
        query = request.query
        return urllib.parse.urlunsplit(
            (public_stream_scheme(base.scheme), base.netloc, path, query, "")
        )

    def websocket_target(
        self, request: HttpRequest
    ) -> tuple[TenantConfig, Provider, str, str] | None:
        parts = unquoted_path_parts(request.path)
        if len(parts) != 7 or parts[0] != "ws":
            return None
        tenant_slug = "" if parts[1] == SINGLE_TENANT_WS_SLUG else parts[1]
        provider = _provider(parts[2])
        try:
            expires = int(parts[3])
        except ValueError:
            return None
        token = parts[4]
        item_id, kind = parts[5], parts[6]
        if provider is None or kind not in {"sermon", "service"}:
            return None
        tenant = self.config.tenants.get(tenant_slug)
        if tenant is None or tenant.provider != provider:
            return None
        if not verify_stream_token(
            tenant.stream_token_key, provider, tenant.slug, item_id, kind, expires, token
        ):
            return None
        return tenant, provider, item_id, kind

    async def handle_websocket(
        self,
        request: HttpRequest,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        target = self.websocket_target(request)
        key = request.headers.get("sec-websocket-key", "")
        upgrade = request.headers.get("upgrade", "").lower()
        connection_tokens = {
            token.strip().lower() for token in request.headers.get("connection", "").split(",")
        }
        try:
            key_bytes = base64.b64decode(key.encode(), validate=True)
        except ValueError:
            key_bytes = b""
        valid_upgrade = (
            upgrade == "websocket"
            and "upgrade" in connection_tokens
            and request.headers.get("sec-websocket-version") == "13"
            and len(key_bytes) == 16
        )
        if target is None or not valid_upgrade:
            writer.write(http_response(403, b"Forbidden"))
            await writer.drain()
            writer.close()
            return
        tenant, provider, item_id, kind = target
        if provider == "telnyx":
            stream_url = self.upgrade_stream_url(request)
            if stream_url is None or not verify_telnyx_signature(
                tenant.auth_token,
                stream_url,
                request.headers.get("telnyx-timestamp"),
                request.headers.get("telnyx-signature-ed25519"),
            ):
                writer.write(http_response(403, b"Forbidden"))
                await writer.drain()
                writer.close()
                return
        websocket = WebSocket(reader, writer)
        await websocket.accept(key)
        cache = self.caches[tenant.slug]
        manifest = await asyncio.to_thread(cache.get)
        candidates = manifest.items if manifest else ()
        item = next((candidate for candidate in candidates if candidate.id == item_id), None)
        url = pcm_url(item, kind) if item is not None else None
        if item is None or url is None:
            await websocket.close(1008)
            return
        session = PlaybackSession(
            websocket,
            provider,
            url,
            self.range_fetcher,
            frame_interval=self.frame_interval,
        )
        await session.run()

    async def handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        request = await read_http_request(reader)
        if request is None:
            writer.write(http_response(400, b"Bad Request"))
            await writer.drain()
            writer.close()
            return
        try:
            if request.path == "/healthz" and request.method == "GET":
                status, body, content_type = 200, b"ok\n", "text/plain; charset=utf-8"
            elif request.path.startswith("/ws/"):
                await self.handle_websocket(request, reader, writer)
                return
            else:
                status, body, content_type = await self.webhook_response(request)
            writer.write(http_response(status, body, content_type))
            await writer.drain()
        except (OSError, ValueError, json.JSONDecodeError):
            if not writer.is_closing():
                writer.write(http_response(500, b"Internal Server Error"))
                await writer.drain()
        finally:
            if not writer.is_closing():
                writer.close()


async def serve(config: StreamServerConfig) -> None:
    if not config.tenants:
        raise ValueError("configure MANIFEST_URL/AUTH_TOKEN/PROVIDER or TENANTS_JSON/TENANTS_FILE")
    app = DialStreamApplication(config)
    server = await asyncio.start_server(app.handle_client, config.host, config.port)
    async with server:
        await server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Georg Dial-a-Sermon PCM stream server")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    config = load_config()
    if args.host is not None or args.port is not None:
        config = StreamServerConfig(
            tenants=config.tenants,
            stream_public_base_url=config.stream_public_base_url,
            host=args.host or config.host,
            port=args.port or config.port,
            token_ttl_seconds=config.token_ttl_seconds,
        )
    asyncio.run(serve(config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
