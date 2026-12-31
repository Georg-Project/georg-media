# SPDX-License-Identifier: AGPL-3.0-only
"""Offline tests for the multi-tenant PCM WebSocket stream server."""

import asyncio
import base64
import hashlib
import hmac
import http.server
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from georg.dial_a_sermon.pcm import PCM_FETCH_BYTES, PCM_FRAME_BYTES
from georg.dial_a_sermon.stream_server import (
    DialStreamApplication,
    PcmAvailabilityCache,
    PlaybackSession,
    StreamServerConfig,
    TenantConfig,
    WebSocket,
    build_stream_url,
    fetch_range,
    load_tenants,
    sign_stream_token,
    verify_stream_token,
)

TOKEN = "test-auth-token"
ORIGIN = "https://archive.example.org"


def manifest_bytes(*, service_pcm: bool = False) -> bytes:
    item: dict[str, object] = {
        "id": "item-1",
        "date": "2026-12-24",
        "title": "Christmas Eve",
        "sermon_audio_url": f"{ORIGIN}/sermon.mp3",
        "sermon_pcm_url": f"{ORIGIN}/sermon.pcm",
        "service_audio_url": f"{ORIGIN}/service.mp3",
    }
    if service_pcm:
        item["service_pcm_url"] = f"{ORIGIN}/service.pcm"
    return json.dumps({"schema": 1, "church_name": "Example Church", "items": [item]}).encode()


def twilio_signature(url: str, params: dict[str, str], token: str = TOKEN) -> str:
    signing = url + "".join(key + params[key] for key in sorted(params))
    digest = hmac.new(token.encode(), signing.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def telnyx_keypair(seed: int = 7) -> tuple[Ed25519PrivateKey, str]:
    private = Ed25519PrivateKey.from_private_bytes(bytes([seed]) * 32)
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return private, base64.b64encode(public).decode()


def telnyx_signed_headers(body: bytes, timestamp: int, seed: int = 7) -> dict[str, str]:
    private, _public = telnyx_keypair(seed)
    signed = str(timestamp).encode() + b"|" + body
    signature = base64.b64encode(private.sign(signed)).decode()
    return {"telnyx-timestamp": str(timestamp), "telnyx-signature-ed25519": signature}


def tenant(
    slug: str = "chapel",
    provider: str = "twilio",
    auth_token: str = TOKEN,
    stream_token_secret: str | None = None,
) -> TenantConfig:
    return TenantConfig(
        slug=slug,
        manifest_url=f"{ORIGIN}/phone/manifest.json",
        provider=provider,  # type: ignore[arg-type]
        auth_token=auth_token,
        stream_token_secret=stream_token_secret,
    )


def app_for(
    pcm: bytes = bytes(PCM_FRAME_BYTES * 3),
    *,
    tenant_slug: str = "chapel",
    provider: str = "twilio",
    auth_token: str = TOKEN,
    stream_token_secret: str | None = None,
    frame_interval: float = 0,
    service_pcm: bool = True,
    availability_probe: Any = None,
) -> tuple[DialStreamApplication, list[tuple[int, int]]]:
    ranges: list[tuple[int, int]] = []

    def range_fetcher(url: str, offset: int, length: int) -> bytes:
        assert url == f"{ORIGIN}/sermon.pcm"
        ranges.append((offset, length))
        return pcm[offset : offset + length]

    config = StreamServerConfig(
        tenants={tenant_slug: tenant(tenant_slug, provider, auth_token, stream_token_secret)},
        stream_public_base_url="wss://stream.example.org",
    )
    return (
        DialStreamApplication(
            config,
            manifest_fetcher=lambda url: manifest_bytes(service_pcm=service_pcm),
            range_fetcher=range_fetcher,
            availability_probe=availability_probe,
            frame_interval=frame_interval,
        ),
        ranges,
    )


async def with_server(
    app: DialStreamApplication,
    operation: Any,
) -> Any:
    server = await asyncio.start_server(app.handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        return await operation(port)
    finally:
        server.close()
        await server.wait_closed()


async def raw_http(port: int, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    response = await reader.read()
    writer.close()
    await writer.wait_closed()
    return response


def test_multi_tenant_json_and_single_tenant_env_loading(tmp_path: Any) -> None:
    tenants = load_tenants(
        {
            "TENANTS_JSON": json.dumps(
                {
                    "alpha": {
                        "manifest_url": "https://alpha.example.org/phone/manifest.json",
                        "provider": "twilio",
                        "auth_token": "alpha-token",
                    },
                    "beta": {
                        "manifest_url": "https://beta.example.org/phone/manifest.json",
                        "provider": "plivo",
                        "auth_token": "beta-token",
                    },
                }
            )
        }
    )
    assert sorted(tenants) == ["alpha", "beta"]
    assert tenants["beta"].provider == "plivo"

    telnyx_tenants = load_tenants(
        {
            "TENANTS_JSON": json.dumps(
                {
                    "delta": {
                        "manifest_url": "https://delta.example.org/phone/manifest.json",
                        "provider": "telnyx",
                        "auth_token": "delta-key",
                    }
                }
            )
        }
    )
    assert telnyx_tenants["delta"].provider == "telnyx"

    secret_tenants = load_tenants(
        {
            "TENANTS_JSON": json.dumps(
                {
                    "epsilon": {
                        "manifest_url": "https://epsilon.example.org/phone/manifest.json",
                        "provider": "telnyx",
                        "auth_token": "epsilon-key",
                        "stream_token_secret": "epsilon-stream-secret",
                    }
                }
            )
        }
    )
    assert secret_tenants["epsilon"].stream_token_key == "epsilon-stream-secret"

    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "gamma": {
                    "manifest_url": "https://gamma.example.org/phone/manifest.json",
                    "provider": "twilio",
                    "auth_token": "gamma-token",
                }
            }
        )
    )
    assert load_tenants({"TENANTS_FILE": str(path)})["gamma"].auth_token == "gamma-token"

    single = load_tenants(
        {
            "MANIFEST_URL": "https://one.example.org/phone/manifest.json",
            "PROVIDER": "plivo",
            "AUTH_TOKEN": "one-token",
        }
    )
    assert single[""].provider == "plivo"

    single_telnyx = load_tenants(
        {
            "MANIFEST_URL": "https://one.example.org/phone/manifest.json",
            "PROVIDER": "telnyx",
            "AUTH_TOKEN": "one-key",
        }
    )
    assert single_telnyx[""].provider == "telnyx"

    single_secret = load_tenants(
        {
            "MANIFEST_URL": "https://one.example.org/phone/manifest.json",
            "PROVIDER": "telnyx",
            "AUTH_TOKEN": "one-key",
            "STREAM_TOKEN_SECRET": "one-stream-secret",
        }
    )
    assert single_secret[""].stream_token_key == "one-stream-secret"

    with pytest.raises(ValueError, match="stream_token_secret"):
        load_tenants(
            {
                "TENANTS_JSON": json.dumps(
                    {
                        "zeta": {
                            "manifest_url": "https://zeta.example.org/phone/manifest.json",
                            "provider": "twilio",
                            "auth_token": "zeta-token",
                            "stream_token_secret": "",
                        }
                    }
                )
            }
        )

    for reserved in ("ws", "default"):
        with pytest.raises(ValueError, match="reserved"):
            load_tenants(
                {
                    "TENANTS_JSON": json.dumps(
                        {
                            reserved: {
                                "manifest_url": "https://reserved.example.org/phone/manifest.json",
                                "provider": "twilio",
                                "auth_token": "reserved-token",
                            }
                        }
                    )
                }
            )


def test_fetch_range_rejects_redirect_without_following_it() -> None:
    followed: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            followed.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/secret")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", "bytes 0-9/640")
            self.end_headers()
            self.wfile.write(b"0123456789")

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/redirect"
        with pytest.raises(urllib.error.HTTPError) as caught:
            fetch_range(url, 0, 640)
        assert caught.value.code == 302
        assert followed == ["/redirect"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_signed_stream_token_verification_and_expiry() -> None:
    expires = 2_000_000_000
    token = sign_stream_token(TOKEN, "twilio", "chapel", "item-1", "sermon", expires)
    assert verify_stream_token(TOKEN, "twilio", "chapel", "item-1", "sermon", expires, token, now=1)
    assert not verify_stream_token(
        TOKEN, "twilio", "chapel", "item-1", "sermon", expires, token, now=expires
    )
    assert not verify_stream_token(
        TOKEN, "twilio", "other", "item-1", "sermon", expires, token, now=1
    )
    assert not verify_stream_token(
        TOKEN, "twilio", "chapel", "item-1", "sermon", expires, token[:-1] + "x", now=1
    )


def test_build_stream_url_signs_multitenant_path() -> None:
    url = build_stream_url(
        "wss://stream.example.org/base",
        "twilio",
        tenant(),
        "item/1",
        "sermon",
        now=100,
    )
    split = urllib.parse.urlsplit(url)
    assert split.scheme == "wss"
    assert split.path.startswith("/ws/chapel/twilio/1000/")
    assert split.path.endswith("/item%2F1/sermon")
    assert split.query == ""
    parts = split.path.strip("/").split("/")
    expires = int(parts[3])
    token = parts[4]
    assert expires == 100 + 15 * 60
    assert verify_stream_token(
        TOKEN,
        "twilio",
        "chapel",
        "item/1",
        "sermon",
        expires,
        token,
        now=101,
    )


def test_build_stream_url_normalizes_https_public_base_to_wss() -> None:
    url = build_stream_url(
        "https://stream.example.org",
        "twilio",
        tenant(),
        "item-1",
        "sermon",
        now=100,
    )
    assert urllib.parse.urlsplit(url).scheme == "wss"


def test_build_stream_url_uses_optional_stream_token_secret() -> None:
    protected = tenant(stream_token_secret="stream-secret")
    url = build_stream_url(
        "wss://stream.example.org",
        "twilio",
        protected,
        "item-1",
        "sermon",
        now=100,
    )
    parts = urllib.parse.urlsplit(url).path.strip("/").split("/")
    expires = int(parts[3])
    token = parts[4]
    assert verify_stream_token(
        "stream-secret", "twilio", "chapel", "item-1", "sermon", expires, token, now=101
    )
    assert not verify_stream_token(
        TOKEN, "twilio", "chapel", "item-1", "sermon", expires, token, now=101
    )


def test_healthz_and_signed_multitenant_twilio_webhook() -> None:
    app, _ranges = app_for()

    async def scenario(port: int) -> None:
        assert b"200 OK" in await raw_http(port, b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
        params = {"Digits": "1"}
        body = urllib.parse.urlencode(params).encode()
        url = "https://phone.example.org/chapel/twilio"
        signature = twilio_signature(url, params)
        request = (
            b"POST /chapel/twilio HTTP/1.1\r\n"
            b"Host: phone.example.org\r\n"
            b"X-Forwarded-Proto: https\r\n"
            b"X-Twilio-Signature: " + signature.encode() + b"\r\n"
            b"Content-Type: application/x-www-form-urlencoded\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        response = await raw_http(port, request)
        assert b"200 OK" in response
        assert b'<Connect><Stream url="wss://stream.example.org/ws/chapel/twilio/' in response
        assert b"<Gather" not in response

        bad = request.replace(signature.encode(), b"invalid")
        assert b"403 Forbidden" in await raw_http(port, bad)

    asyncio.run(with_server(app, scenario))


def test_webhook_falls_back_to_play_when_pcm_url_is_absent() -> None:
    app, _ranges = app_for(service_pcm=False)

    async def scenario(port: int) -> None:
        params = {"Digits": "2"}
        body = urllib.parse.urlencode(params).encode()
        url = "https://phone.example.org/chapel/twilio"
        signature = twilio_signature(url, params)
        request = (
            b"POST /chapel/twilio HTTP/1.1\r\n"
            b"Host: phone.example.org\r\n"
            b"X-Forwarded-Proto: https\r\n"
            b"X-Twilio-Signature: "
            + signature.encode()
            + b"\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        response = await raw_http(port, request)
        assert b"200 OK" in response
        assert b"<Play>https://archive.example.org/service.mp3</Play>" in response
        assert b"<Connect>" not in response

    asyncio.run(with_server(app, scenario))


def test_webhook_falls_back_to_play_when_pcm_probe_fails() -> None:
    def failing_probe(url: str, offset: int, length: int) -> bytes:
        raise urllib.error.URLError("offline test probe failure")

    app, _ranges = app_for(availability_probe=failing_probe)

    async def scenario(port: int) -> None:
        params = {"Digits": "1"}
        body = urllib.parse.urlencode(params).encode()
        url = "https://phone.example.org/chapel/twilio"
        signature = twilio_signature(url, params)
        request = (
            b"POST /chapel/twilio HTTP/1.1\r\n"
            b"Host: phone.example.org\r\n"
            b"X-Forwarded-Proto: https\r\n"
            b"X-Twilio-Signature: "
            + signature.encode()
            + b"\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        response = await raw_http(port, request)
        assert b"200 OK" in response
        assert b"<Play>https://archive.example.org/sermon.mp3</Play>" in response
        assert b"<Connect>" not in response

    asyncio.run(with_server(app, scenario))


def test_pcm_availability_cache_caches_results_expires_and_is_bounded() -> None:
    now = 1_000.0
    calls: list[str] = []
    failures = True

    def clock() -> float:
        return now

    def probe(url: str, offset: int, length: int) -> bytes:
        assert (offset, length) == (0, 1)
        calls.append(url)
        if failures:
            raise urllib.error.URLError("missing")
        return b"x"

    cache = PcmAvailabilityCache(probe, ttl_seconds=60, max_entries=2, clock=clock)
    assert not cache.available(f"{ORIGIN}/a.pcm")
    assert not cache.available(f"{ORIGIN}/a.pcm")
    assert calls == [f"{ORIGIN}/a.pcm"]

    failures = False
    now += 61
    assert cache.available(f"{ORIGIN}/a.pcm")
    assert cache.available(f"{ORIGIN}/a.pcm")
    assert calls == [f"{ORIGIN}/a.pcm", f"{ORIGIN}/a.pcm"]

    cache.available(f"{ORIGIN}/b.pcm")
    cache.available(f"{ORIGIN}/c.pcm")
    cache.available(f"{ORIGIN}/d.pcm")
    assert len(cache._entries) == 2
    assert all(len(key) == 64 for key in cache._entries)


def test_manifest_fetcher_uses_service_pcm_when_present() -> None:
    app, _ranges = app_for()
    cache = app.caches["chapel"]
    manifest = cache.get()
    assert manifest is not None
    assert manifest.items[0].service_pcm_url == f"{ORIGIN}/service.pcm"


def masked_client_frame(payload: bytes, opcode: int = 1, *, finished: bool = True) -> bytes:
    mask = b"\x01\x02\x03\x04"
    length = len(payload)
    first = (0x80 if finished else 0) | opcode
    if length < 126:
        header = bytes((first, 0x80 | length))
    else:
        header = bytes((first, 0x80 | 126)) + length.to_bytes(2, "big")
    return header + mask + bytes(value ^ mask[index % 4] for index, value in enumerate(payload))


async def read_server_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first_two = await reader.readexactly(2)
    first, second = first_two
    opcode = first & 0x0F
    length = second & 0x7F
    if length == 126:
        length = int.from_bytes(await reader.readexactly(2), "big")
    elif length == 127:
        length = int.from_bytes(await reader.readexactly(8), "big")
    payload = await reader.readexactly(length) if length else b""
    return opcode, payload


def websocket_path(expires: int = 2_000_000_000) -> str:
    token = sign_stream_token(TOKEN, "twilio", "chapel", "item-1", "sermon", expires)
    return f"/ws/chapel/twilio/{expires}/{token}/item-1/sermon"


def test_websocket_answers_ping_with_pong() -> None:
    app, _ranges = app_for()

    async def scenario(port: int) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        key = base64.b64encode(b"0123456789abcdef").decode()
        writer.write(
            (
                f"GET {websocket_path()} HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        response = await reader.readuntil(b"\r\n\r\n")
        assert response.startswith(b"HTTP/1.1 101 ")
        writer.write(masked_client_frame(b"ping", opcode=9))
        await writer.drain()
        opcode, payload = await read_server_frame(reader)
        assert (opcode, payload) == (10, b"ping")
        writer.close()
        await writer.wait_closed()

    asyncio.run(with_server(app, scenario))


def test_invalid_or_expired_websocket_upgrade_is_forbidden() -> None:
    app, _ranges = app_for()

    async def scenario(port: int) -> None:
        expired = websocket_path(expires=1)
        request = (
            f"GET {expired} HTTP/1.1\r\n"
            "Host: stream.example.org\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
        assert b"403 Forbidden" in await raw_http(port, request)

    asyncio.run(with_server(app, scenario))


def test_twilio_websocket_streams_progressive_mulaw_ranges() -> None:
    pcm = bytes(index % 256 for index in range(PCM_FRAME_BYTES * 4))
    app, ranges = app_for(pcm)

    async def scenario(port: int) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        key = base64.b64encode(os.urandom(16)).decode()
        path = websocket_path()
        writer.write(
            (
                f"GET {path} HTTP/1.1\r\n"
                "Host: stream.example.org\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        assert b"101 Switching Protocols" in head
        start = {"event": "start", "streamSid": "stream-1", "start": {"streamSid": "stream-1"}}
        writer.write(masked_client_frame(json.dumps(start).encode()))
        await writer.drain()

        media_payloads = []
        close_seen = False
        for _ in range(10):
            opcode, payload = await asyncio.wait_for(read_server_frame(reader), 2)
            if opcode == 8:
                close_seen = True
                break
            assert opcode == 1
            message = json.loads(payload)
            if message.get("event") == "media":
                media_payloads.append(base64.b64decode(message["media"]["payload"]))
            if len(media_payloads) == 4:
                continue
        assert close_seen
        assert len(media_payloads) == 4
        assert all(len(payload) == 160 for payload in media_payloads)
        assert ranges[0] == (0, PCM_FETCH_BYTES)
        writer.close()

    asyncio.run(with_server(app, scenario))


class MemoryWriter:
    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


def test_websocket_parser_unmasks_and_joins_fragmented_text() -> None:
    async def scenario() -> None:
        reader = asyncio.StreamReader()
        writer = MemoryWriter()
        first = masked_client_frame(b'{"event":"dtmf",', finished=False)
        second = masked_client_frame(b'"digit":"4"}', opcode=0)
        ping = masked_client_frame(b"ping", opcode=9)
        reader.feed_data(first + second + ping)
        reader.feed_eof()
        websocket = WebSocket(reader, writer)  # type: ignore[arg-type]
        assert await websocket.read_frame() == (1, b'{"event":"dtmf","digit":"4"}')
        assert await websocket.read_frame() == (9, b"ping")

    asyncio.run(scenario())


def test_websocket_parser_rejects_unmasked_client_frame_with_protocol_close() -> None:
    async def scenario() -> None:
        reader = asyncio.StreamReader()
        writer = MemoryWriter()
        reader.feed_data(b"\x81\x02{}")
        reader.feed_eof()
        websocket = WebSocket(reader, writer)  # type: ignore[arg-type]
        assert await websocket.read_frame() is None
        assert writer.data.startswith(b"\x88\x02\x03\xea")
        assert writer.closed

    asyncio.run(scenario())


class FakeWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []
        self.closed = False

    async def send_json(self, payload: dict[str, object]) -> None:
        self.messages.append(payload)

    async def close(self, code: int = 1000) -> None:
        self.closed = True


def test_telnyx_start_captures_top_level_and_nested_stream_ids() -> None:
    class ScriptedWebSocket(FakeWebSocket):
        def __init__(self, start_message: dict[str, object]) -> None:
            super().__init__()
            self.frames = [(1, json.dumps(start_message).encode()), (8, b"")]

        async def read_frame(self) -> tuple[int, bytes] | None:
            if self.frames:
                return self.frames.pop(0)
            return None

    async def capture(start_message: dict[str, object]) -> PlaybackSession:
        fake = ScriptedWebSocket(start_message)
        session = PlaybackSession(
            fake,  # type: ignore[arg-type]
            "telnyx",
            f"{ORIGIN}/sermon.pcm",
            lambda url, offset, length: b"",
        )
        await session.read_events()
        return session

    async def scenario() -> None:
        top_level = await capture({"event": "start", "stream_id": "top-level-id"})
        assert top_level.provider_stream_id == "top-level-id"
        assert top_level.started.is_set()

        nested = await capture({"event": "start", "start": {"stream_id": "nested-id"}})
        assert nested.provider_stream_id == "nested-id"
        assert nested.started.is_set()

    asyncio.run(scenario())


def test_dtmf_tape_deck_offsets_pause_and_stop() -> None:
    async def scenario() -> None:
        fake = FakeWebSocket()
        session = PlaybackSession(
            fake,  # type: ignore[arg-type]
            "twilio",
            f"{ORIGIN}/sermon.pcm",
            lambda url, offset, length: b"",
        )
        session.offset = 10_000_000
        await session.handle_digit("4")
        assert session.offset == 9_040_000
        await session.handle_digit("6")
        assert session.offset == 10_000_000
        await session.handle_digit("1")
        assert session.offset == 400_000
        await session.handle_digit("3")
        assert session.offset == 10_000_000
        assert fake.messages[-1] == {"event": "clear", "streamSid": ""}
        await session.handle_digit("5")
        assert session.paused
        await session.handle_digit("5")
        assert not session.paused
        await session.handle_digit("0")
        assert session.stopped
        assert fake.closed

        session.offset = 100
        await session.seek(-30)
        assert session.offset == 0

    asyncio.run(scenario())


def test_plivo_frame_is_base64_640_byte_l16_and_clear_event() -> None:
    async def scenario() -> None:
        fake = FakeWebSocket()
        session = PlaybackSession(
            fake,  # type: ignore[arg-type]
            "plivo",
            f"{ORIGIN}/sermon.pcm",
            lambda url, offset, length: b"",
        )
        frame = bytes(range(256)) + bytes(384)
        assert len(frame) == PCM_FRAME_BYTES
        await session.send_audio_frame(frame)
        message = fake.messages[0]
        assert message["event"] == "playAudio"
        media = message["media"]
        assert isinstance(media, dict)
        assert media["contentType"] == "audio/x-l16"
        assert media["sampleRate"] == 16000
        assert base64.b64decode(str(media["payload"])) == frame
        await session.clear_provider_buffer()
        assert fake.messages[-1] == {"event": "clearAudio", "streamId": ""}

    asyncio.run(scenario())


def test_seek_during_paced_frame_does_not_close_playback() -> None:
    async def scenario() -> None:
        fake = FakeWebSocket()
        session = PlaybackSession(
            fake,  # type: ignore[arg-type]
            "telnyx",
            f"{ORIGIN}/sermon.pcm",
            lambda url, offset, length: b"",
            frame_interval=0.02,
        )
        session.next_frame_at = time.monotonic() + 0.02
        paced = asyncio.create_task(session.pace_frame())
        await asyncio.sleep(0)
        session.next_frame_at = None
        await paced
        assert session.next_frame_at is None
        assert not fake.closed

    asyncio.run(scenario())


def test_progressive_pump_uses_bounded_sequential_ranges_until_eof() -> None:
    async def scenario() -> None:
        pcm = bytes(PCM_FETCH_BYTES + PCM_FRAME_BYTES)
        calls: list[tuple[int, int]] = []

        def ranged(url: str, offset: int, length: int) -> bytes:
            calls.append((offset, length))
            return pcm[offset : offset + length]

        fake = FakeWebSocket()
        session = PlaybackSession(fake, "plivo", f"{ORIGIN}/sermon.pcm", ranged, frame_interval=0)  # type: ignore[arg-type]
        await session.pump()
        assert calls == [(0, PCM_FETCH_BYTES), (PCM_FETCH_BYTES, PCM_FETCH_BYTES)]
        media_messages = [
            message for message in fake.messages if message.get("event") == "playAudio"
        ]
        assert len(media_messages) == (PCM_FETCH_BYTES // PCM_FRAME_BYTES) + 1
        assert fake.closed

    asyncio.run(scenario())


def test_multitenant_route_matching_and_slug_validation() -> None:
    config = StreamServerConfig(
        tenants={
            "alpha": tenant("alpha", "twilio"),
            "beta": tenant("beta", "plivo"),
        },
        stream_public_base_url="wss://stream.example.org",
    )
    app = DialStreamApplication(config, manifest_fetcher=lambda url: manifest_bytes())
    routed = app.route_tenant("/alpha/twilio")
    assert routed is not None and routed[0].slug == "alpha"
    assert app.route_tenant("/alpha/plivo") is None
    assert app.route_tenant("/missing/twilio") is None
    assert app.route_tenant("/twilio") is None

    with pytest.raises(ValueError, match="tenant slug"):
        load_tenants(
            {
                "TENANTS_JSON": json.dumps(
                    {
                        "Bad Slug": {
                            "manifest_url": "https://x.example.org/phone/manifest.json",
                            "provider": "twilio",
                            "auth_token": "token",
                        }
                    }
                )
            }
        )


def test_nested_and_direct_dtmf_message_shapes() -> None:
    assert PlaybackSession._digit({"event": "dtmf", "dtmf": {"digit": "4"}}) == "4"
    assert PlaybackSession._digit({"event": "dtmf", "digit": "6"}) == "6"
    assert PlaybackSession._digit({"event": "digit", "Digits": "0"}) == "0"
    assert PlaybackSession._digit({"event": "dtmf", "dtmf": {"digit": "12"}}) is None


def test_signed_multitenant_telnyx_webhook_and_texml_stream() -> None:
    _private, public_key = telnyx_keypair()
    app, _ranges = app_for(provider="telnyx", auth_token=public_key)

    async def scenario(port: int) -> None:
        body = urllib.parse.urlencode({"Digits": "1"}).encode()
        timestamp = int(time.time())
        headers = telnyx_signed_headers(body, timestamp)
        request = (
            b"POST /chapel/telnyx HTTP/1.1\r\n"
            b"Host: phone.example.org\r\n"
            b"Content-Type: application/x-www-form-urlencoded\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + f"Telnyx-Timestamp: {headers['telnyx-timestamp']}\r\n".encode()
            + b"Telnyx-Signature-Ed25519: "
            + headers["telnyx-signature-ed25519"].encode()
            + b"\r\n\r\n"
            + body
        )
        response = await raw_http(port, request)
        assert b"200 OK" in response
        assert b'<Connect><Stream url="wss://stream.example.org/ws/chapel/telnyx/' in response
        assert b'bidirectionalMode="rtp"' in response
        assert b'bidirectionalCodec="PCMU"' in response
        assert b'bidirectionalSamplingRate="8000"' in response

        forged = request.replace(b"Digits=1", b"Digits=2")
        assert b"403 Forbidden" in await raw_http(port, forged)
        expired_headers = telnyx_signed_headers(body, timestamp - 301)
        expired = request.replace(
            headers["telnyx-timestamp"].encode(), expired_headers["telnyx-timestamp"].encode()
        ).replace(
            headers["telnyx-signature-ed25519"].encode(),
            expired_headers["telnyx-signature-ed25519"].encode(),
        )
        assert b"403 Forbidden" in await raw_http(port, expired)

    asyncio.run(with_server(app, scenario))


def telnyx_websocket_path(signing_secret: str, expires: int = 2_000_000_000) -> str:
    token = sign_stream_token(signing_secret, "telnyx", "chapel", "item-1", "sermon", expires)
    return f"/ws/chapel/telnyx/{expires}/{token}/item-1/sermon"


def telnyx_upgrade_headers(
    path: str, timestamp: int | None = None, seed: int = 7
) -> dict[str, str]:
    moment = int(time.time()) if timestamp is None else timestamp
    stream_url = f"wss://stream.example.org{path}"
    return telnyx_signed_headers(stream_url.encode(), moment, seed)


def test_telnyx_websocket_start_media_dtmf_clear_and_stop_end_to_end() -> None:
    _private, public_key = telnyx_keypair()
    pcm = bytes(index % 256 for index in range(PCM_FETCH_BYTES * 2))
    app, _ranges = app_for(pcm, provider="telnyx", auth_token=public_key, frame_interval=0.001)

    async def scenario(port: int) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        key = base64.b64encode(os.urandom(16)).decode()
        path = telnyx_websocket_path(public_key)
        upgrade_headers = telnyx_upgrade_headers(path)
        writer.write(
            (
                f"GET {path} HTTP/1.1\r\n"
                "Host: stream.example.org\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"Telnyx-Timestamp: {upgrade_headers['telnyx-timestamp']}\r\n"
                "Telnyx-Signature-Ed25519: "
                f"{upgrade_headers['telnyx-signature-ed25519']}\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        assert b"101 Switching Protocols" in head
        start = {"event": "start", "stream_id": "telnyx-stream-1"}
        writer.write(masked_client_frame(json.dumps(start).encode()))
        dtmf = {"event": "dtmf", "dtmf": {"digit": "4"}}
        writer.write(masked_client_frame(json.dumps(dtmf).encode()))
        await writer.drain()

        seen_media = False
        seen_clear = False
        close_seen = False
        stop_sent = False
        for _ in range(30):
            opcode, payload = await asyncio.wait_for(read_server_frame(reader), 3)
            if opcode == 8:
                close_seen = True
                break
            assert opcode == 1
            message = json.loads(payload)
            if message.get("event") == "media":
                seen_media = True
                assert "streamSid" not in message
                assert len(base64.b64decode(message["media"]["payload"])) == 160
                if not stop_sent:
                    writer.write(masked_client_frame(json.dumps({"event": "stop"}).encode()))
                    await writer.drain()
                    stop_sent = True
            if message == {"event": "clear"}:
                seen_clear = True
        assert seen_media
        assert seen_clear
        assert stop_sent
        assert close_seen
        writer.close()

    asyncio.run(with_server(app, scenario))


def test_telnyx_websocket_upgrade_requires_valid_ed25519_stream_url_signature() -> None:
    _private, public_key = telnyx_keypair()
    app, _ranges = app_for(provider="telnyx", auth_token=public_key)

    def request_for(path: str, headers: dict[str, str]) -> bytes:
        signature_headers = "".join(
            f"{name}: {value}\r\n" for name, value in headers.items()
        ).encode()
        return (
            (
                f"GET {path} HTTP/1.1\r\n"
                "Host: stream.example.org\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                "Sec-WebSocket-Version: 13\r\n"
            ).encode()
            + signature_headers
            + b"\r\n"
        )

    async def scenario(port: int) -> None:
        path = telnyx_websocket_path(public_key)
        now = int(time.time())

        missing = request_for(path, {})
        assert b"403 Forbidden" in await raw_http(port, missing)

        wrong_key_headers = telnyx_upgrade_headers(path, seed=8)
        invalid = request_for(
            path,
            {
                "Telnyx-Timestamp": wrong_key_headers["telnyx-timestamp"],
                "Telnyx-Signature-Ed25519": wrong_key_headers["telnyx-signature-ed25519"],
            },
        )
        assert b"403 Forbidden" in await raw_http(port, invalid)

        malformed = request_for(
            path,
            {
                "Telnyx-Timestamp": str(now),
                "Telnyx-Signature-Ed25519": "not-valid-base64!",
            },
        )
        assert b"403 Forbidden" in await raw_http(port, malformed)

        wrong_url_headers = telnyx_signed_headers(b"wss://stream.example.org/wrong-stream-url", now)
        wrong_url = request_for(
            path,
            {
                "Telnyx-Timestamp": wrong_url_headers["telnyx-timestamp"],
                "Telnyx-Signature-Ed25519": wrong_url_headers["telnyx-signature-ed25519"],
            },
        )
        assert b"403 Forbidden" in await raw_http(port, wrong_url)

        expired_headers = telnyx_upgrade_headers(path, timestamp=now - 301)
        expired = request_for(
            path,
            {
                "Telnyx-Timestamp": expired_headers["telnyx-timestamp"],
                "Telnyx-Signature-Ed25519": expired_headers["telnyx-signature-ed25519"],
            },
        )
        assert b"403 Forbidden" in await raw_http(port, expired)

    asyncio.run(with_server(app, scenario))


def test_telnyx_upgrade_signature_matches_exact_emitted_texml_stream_url() -> None:
    _private, public_key = telnyx_keypair()
    app, _ranges = app_for(provider="telnyx", auth_token=public_key)

    async def scenario(port: int) -> None:
        body = urllib.parse.urlencode({"Digits": "1"}).encode()
        webhook_headers = telnyx_signed_headers(body, int(time.time()))
        webhook = (
            b"POST /chapel/telnyx HTTP/1.1\r\n"
            b"Host: phone.example.org\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + f"Telnyx-Timestamp: {webhook_headers['telnyx-timestamp']}\r\n".encode()
            + b"Telnyx-Signature-Ed25519: "
            + webhook_headers["telnyx-signature-ed25519"].encode()
            + b"\r\n\r\n"
            + body
        )
        response = await raw_http(port, webhook)
        assert b"200 OK" in response
        xml_body = response.split(b"\r\n\r\n", 1)[1]
        stream = ET.fromstring(xml_body).find("./Connect/Stream")
        assert stream is not None
        emitted_url = stream.attrib["url"]
        emitted = urllib.parse.urlsplit(emitted_url)
        assert emitted.scheme == "wss"
        assert emitted.netloc == "stream.example.org"
        target = emitted.path + (f"?{emitted.query}" if emitted.query else "")

        timestamp = int(time.time())
        upgrade_headers = telnyx_signed_headers(emitted_url.encode(), timestamp)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write(
            (
                f"GET {target} HTTP/1.1\r\n"
                "Host: internal-alb.example.org\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"Telnyx-Timestamp: {upgrade_headers['telnyx-timestamp']}\r\n"
                "Telnyx-Signature-Ed25519: "
                f"{upgrade_headers['telnyx-signature-ed25519']}\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        assert b"101 Switching Protocols" in await reader.readuntil(b"\r\n\r\n")
        writer.close()
        await writer.wait_closed()

    asyncio.run(with_server(app, scenario))


def test_telnyx_websocket_signature_includes_exact_query_string() -> None:
    _private, public_key = telnyx_keypair()
    app, _ranges = app_for(provider="telnyx", auth_token=public_key)

    async def scenario(port: int) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        path = f"{telnyx_websocket_path(public_key)}?caller=spare%20number"
        headers = telnyx_upgrade_headers(path)
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write(
            (
                f"GET {path} HTTP/1.1\r\n"
                "Host: internal-alb.example.org\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"Telnyx-Timestamp: {headers['telnyx-timestamp']}\r\n"
                "Telnyx-Signature-Ed25519: "
                f"{headers['telnyx-signature-ed25519']}\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        assert b"101 Switching Protocols" in await reader.readuntil(b"\r\n\r\n")
        writer.close()
        await writer.wait_closed()

    asyncio.run(with_server(app, scenario))


def test_telnyx_websocket_accepts_optional_stream_token_secret() -> None:
    _private, public_key = telnyx_keypair()
    stream_secret = "separate-stream-secret"
    app, _ranges = app_for(
        provider="telnyx", auth_token=public_key, stream_token_secret=stream_secret
    )

    async def scenario(port: int) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        path = telnyx_websocket_path(stream_secret)
        headers = telnyx_upgrade_headers(path)
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write(
            (
                f"GET {path} HTTP/1.1\r\n"
                "Host: stream.example.org\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"Telnyx-Timestamp: {headers['telnyx-timestamp']}\r\n"
                "Telnyx-Signature-Ed25519: "
                f"{headers['telnyx-signature-ed25519']}\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        assert b"101 Switching Protocols" in head
        writer.close()
        await writer.wait_closed()

    asyncio.run(with_server(app, scenario))


def test_telnyx_frame_is_base64_mulaw_and_clear_event() -> None:
    async def scenario() -> None:
        fake = FakeWebSocket()
        session = PlaybackSession(
            fake,  # type: ignore[arg-type]
            "telnyx",
            f"{ORIGIN}/sermon.pcm",
            lambda url, offset, length: b"",
        )
        frame = bytes(range(256)) + bytes(384)
        assert len(frame) == PCM_FRAME_BYTES
        await session.send_audio_frame(frame)
        message = fake.messages[0]
        assert message["event"] == "media"
        assert set(message) == {"event", "media"}
        media = message["media"]
        assert isinstance(media, dict)
        assert len(base64.b64decode(str(media["payload"]))) == 160
        await session.clear_provider_buffer()
        assert fake.messages[-1] == {"event": "clear"}

    asyncio.run(scenario())
