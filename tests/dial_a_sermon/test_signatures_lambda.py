# SPDX-License-Identifier: AGPL-3.0-only
"""Signature verification and Lambda Function URL tests."""

import base64
import hashlib
import hmac
import json
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from georg.dial_a_sermon import lambda_handler
from georg.dial_a_sermon.manifest import parse_manifest
from georg.dial_a_sermon.signatures import (
    verify_ed25519,
    verify_plivo_signature,
    verify_telnyx_signature,
    verify_twilio_signature,
)

TOKEN = "test-auth-token"
ORIGIN = "https://archive.example.org"


def twilio_signature(url: str, params: dict[str, str]) -> str:
    signing = url
    for key in sorted(params):
        signing += key + params[key]
    digest = hmac.new(TOKEN.encode(), signing.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def plivo_signature(url: str, params: dict[str, str], nonce: str) -> str:
    split = urllib.parse.urlsplit(url)
    query_pairs = urllib.parse.parse_qsl(split.query, keep_blank_values=True)
    query_map: dict[str, str] = {}
    for key, value in query_pairs:
        query_map.setdefault(key, value)
    canonical_query = "&".join(f"{key}={query_map[key]}" for key in sorted(query_map))
    base = urllib.parse.urlunsplit((split.scheme, split.netloc, split.path, "", ""))
    if canonical_query or params:
        base += "?" + canonical_query
    if canonical_query and params:
        base += "."
    base += "".join(key + params[key] for key in sorted(params))
    signing = f"{base}.{nonce}"
    digest = hmac.new(TOKEN.encode(), signing.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def test_plivo_matches_documented_signing_example() -> None:
    url = "https://example.com/abcd?foo=bar"
    params = {
        "Digits": "1234",
        "To": "+15555555555",
        "From": "+15551111111",
        "CallUUID": "example-call-id",
    }
    base = "https://example.com/abcd?foo=bar"
    canonical = base + ".CallUUIDexample-call-idDigits1234From+15551111111To+15555555555"
    signing = f"{canonical}.example-nonce".encode()
    digest = hmac.new(TOKEN.encode(), signing, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode()
    assert verify_plivo_signature(TOKEN, url, params, "example-nonce", expected)


def test_plivo_canonicalizes_callback_query_key_order() -> None:
    unordered = "https://phone.example.org/plivo?route=browse&page=0"
    ordered = "https://phone.example.org/plivo?page=0&route=browse"
    signature = plivo_signature(ordered, {}, "example-nonce")
    assert verify_plivo_signature(TOKEN, unordered, {}, "example-nonce", signature)


def test_twilio_valid_invalid_and_missing_signatures() -> None:
    url = "https://phone.example.org/twilio"
    params = {"Digits": "1", "CallSid": "example-call"}
    signature = twilio_signature(url, params)
    assert verify_twilio_signature(TOKEN, url, params, signature)
    assert not verify_twilio_signature(TOKEN, url, params, signature[:-2] + "xx")
    assert not verify_twilio_signature(TOKEN, url, params, None)
    assert not verify_twilio_signature(TOKEN, url, {"Digits": "2"}, signature)


def test_plivo_valid_invalid_missing_and_multiple_signatures() -> None:
    url = "https://phone.example.org/plivo"
    params = {"Digits": "1", "CallUUID": "example-call"}
    nonce = "example-nonce"
    signature = plivo_signature(url, params, nonce)
    assert verify_plivo_signature(TOKEN, url, params, nonce, signature)
    assert verify_plivo_signature(TOKEN, url, params, nonce, f"invalid,{signature}")
    assert not verify_plivo_signature(TOKEN, url, params, nonce, None)
    assert not verify_plivo_signature(TOKEN, url, params, None, signature)
    assert not verify_plivo_signature(TOKEN, url, params, nonce, signature[:-2] + "xx")


def test_ed25519_matches_rfc_8032_test_vectors() -> None:
    empty_public_key = bytes.fromhex(
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    )
    empty_signature = bytes.fromhex(
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert verify_ed25519(empty_public_key, b"", empty_signature)
    assert not verify_ed25519(empty_public_key, b"x", empty_signature)

    one_octet_public_key = bytes.fromhex(
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c"
    )
    one_octet_signature = bytes.fromhex(
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
    )
    assert verify_ed25519(one_octet_public_key, bytes.fromhex("72"), one_octet_signature)
    assert not verify_ed25519(one_octet_public_key, bytes.fromhex("73"), one_octet_signature)


def telnyx_keypair(seed: int = 7) -> tuple[Ed25519PrivateKey, str]:
    private = Ed25519PrivateKey.from_private_bytes(bytes([seed]) * 32)
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return private, base64.b64encode(public).decode()


def telnyx_signed_headers(
    body: str, timestamp: int = 1_700_000_000, seed: int = 7
) -> dict[str, str]:
    private, _public = telnyx_keypair(seed)
    signed = f"{timestamp}|{body}".encode()
    signature = base64.b64encode(private.sign(signed)).decode()
    return {"telnyx-timestamp": str(timestamp), "telnyx-signature-ed25519": signature}


def test_ed25519_cross_check_with_cryptography_valid_and_tampered() -> None:
    private, public_b64 = telnyx_keypair()
    body = "Digits=1&CallControlId=call-1"
    timestamp = 1_700_000_000
    signed = f"{timestamp}|{body}".encode()
    signature = private.sign(signed)
    public_key = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    private.public_key().verify(signature, signed)
    assert verify_ed25519(public_key, signed, signature)
    assert verify_telnyx_signature(
        public_b64, body, str(timestamp), base64.b64encode(signature).decode(), now=timestamp
    )
    assert not verify_ed25519(public_key, signed + b" ", signature)
    assert not verify_telnyx_signature(
        public_b64,
        body.replace("Digits=1", "Digits=2"),
        str(timestamp),
        base64.b64encode(signature).decode(),
        now=timestamp,
    )
    assert not verify_telnyx_signature(
        public_b64,
        body,
        str(timestamp + 1),
        base64.b64encode(signature).decode(),
        now=timestamp,
    )


def test_telnyx_rejects_expired_future_wrong_key_and_malformed_values() -> None:
    private, public_b64 = telnyx_keypair()
    timestamp = 1_700_000_000
    body = "Digits=1"
    signature = base64.b64encode(private.sign(f"{timestamp}|{body}".encode())).decode()
    assert verify_telnyx_signature(public_b64, body, str(timestamp), signature, now=timestamp + 300)
    assert not verify_telnyx_signature(
        public_b64, body, str(timestamp), signature, now=timestamp + 301
    )
    assert not verify_telnyx_signature(
        public_b64, body, str(timestamp), signature, now=timestamp - 301
    )
    assert not verify_telnyx_signature(
        public_b64, body, str(timestamp + 301), signature, now=timestamp
    )

    _wrong_private, wrong_public = telnyx_keypair(8)
    assert not verify_telnyx_signature(wrong_public, body, str(timestamp), signature, now=timestamp)
    assert not verify_telnyx_signature(
        "not-base64!", body, str(timestamp), signature, now=timestamp
    )
    assert not verify_telnyx_signature(
        public_b64, body, str(timestamp), "not-base64!", now=timestamp
    )
    assert not verify_telnyx_signature(
        base64.b64encode(b"short").decode(), body, str(timestamp), signature, now=timestamp
    )
    assert not verify_telnyx_signature(
        public_b64, body, str(timestamp), base64.b64encode(b"short").decode(), now=timestamp
    )
    assert not verify_telnyx_signature(public_b64, body, "not-time", signature, now=timestamp)
    assert not verify_telnyx_signature(public_b64, body, None, signature, now=timestamp)
    assert not verify_telnyx_signature(public_b64, body, str(timestamp), None, now=timestamp)


def test_telnyx_rejects_noncanonical_s_and_point_encoding() -> None:
    private, public_b64 = telnyx_keypair()
    timestamp = 1_700_000_000
    body = "Digits=1"
    signature = bytearray(private.sign(f"{timestamp}|{body}".encode()))
    order = 2**252 + 27742317777372353535851937790883648493
    signature[32:] = order.to_bytes(32, "little")
    encoded = base64.b64encode(bytes(signature)).decode()
    assert not verify_telnyx_signature(public_b64, body, str(timestamp), encoded, now=timestamp)

    noncanonical_y = ((2**255 - 19) + (1 << 255)).to_bytes(32, "little")
    bad_key = base64.b64encode(noncanonical_y).decode()
    valid_signature = private.sign(f"{timestamp}|{body}".encode())
    valid = base64.b64encode(valid_signature).decode()
    assert not verify_telnyx_signature(bad_key, body, str(timestamp), valid, now=timestamp)

    bad_r_signature = noncanonical_y + valid_signature[32:]
    bad_r = base64.b64encode(bad_r_signature).decode()
    assert not verify_telnyx_signature(public_b64, body, str(timestamp), bad_r, now=timestamp)


def sample_manifest() -> object:
    payload = {
        "schema": 1,
        "church_name": "Example Lutheran Church",
        "items": [
            {
                "id": "example",
                "date": "2026-12-24",
                "title": "Christmas Eve",
                "sermon_audio_url": f"{ORIGIN}/sermon.mp3",
            }
        ],
    }
    return parse_manifest(json.dumps(payload).encode(), f"{ORIGIN}/phone/manifest.json")


def event(
    method: str = "POST",
    path: str = "/twilio",
    query: str = "",
    body: str = "",
    headers: dict[str, str] | None = None,
    base64_body: bool = False,
) -> dict[str, Any]:
    encoded = base64.b64encode(body.encode()).decode() if base64_body else body
    return {
        "rawPath": path,
        "rawQueryString": query,
        "headers": {"host": "phone.example.org", **(headers or {})},
        "body": encoded,
        "isBase64Encoded": base64_body,
        "requestContext": {
            "domainName": "phone.example.org",
            "http": {"method": method},
        },
    }


def install_manifest(monkeypatch: Any) -> None:
    class FakeCache:
        def get(self) -> object:
            return sample_manifest()

    monkeypatch.setattr(lambda_handler, "_cache", lambda url: FakeCache())
    monkeypatch.setenv("MANIFEST_URL", f"{ORIGIN}/phone/manifest.json")
    monkeypatch.setenv("AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("PROVIDER", "twilio")


def test_lambda_post_valid_twilio_signature_returns_xml(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    url = "https://phone.example.org/twilio"
    params = {"Digits": "1"}
    body = urllib.parse.urlencode(params)
    signature = twilio_signature(url, params)
    result = lambda_handler.lambda_handler(
        event(body=body, headers={"x-twilio-signature": signature}), None
    )
    assert result["statusCode"] == 200
    assert result["headers"]["content-type"] == "application/xml; charset=utf-8"
    root = ET.fromstring(result["body"])
    assert root.tag == "Response"
    assert root.find("Gather/Play") is not None


def test_lambda_post_base64_body_valid_signature(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    url = "https://phone.example.org/twilio"
    params = {"Digits": "1"}
    body = urllib.parse.urlencode(params)
    signature = twilio_signature(url, params)
    result = lambda_handler.lambda_handler(
        event(body=body, headers={"x-twilio-signature": signature}, base64_body=True), None
    )
    assert result["statusCode"] == 200


def test_lambda_invalid_and_missing_signature_return_403(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    assert lambda_handler.lambda_handler(event(), None)["statusCode"] == 403
    forged = event(headers={"x-twilio-signature": "invalid"}, body="Digits=1")
    assert lambda_handler.lambda_handler(forged, None)["statusCode"] == 403


def test_lambda_get_valid_twilio_signature(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    url = "https://phone.example.org/twilio"
    result = lambda_handler.lambda_handler(
        event(
            method="GET",
            headers={"x-twilio-signature": twilio_signature(url, {})},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert "Press 1 for the latest sermon" in result["body"]


def test_lambda_plivo_path_signature(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    url = "https://phone.example.org/plivo"
    params = {"Digits": "1"}
    nonce = "example-nonce"
    body = urllib.parse.urlencode(params)
    headers = {
        "x-plivo-signature-v3": plivo_signature(url, params, nonce),
        "x-plivo-signature-v3-nonce": nonce,
    }
    result = lambda_handler.lambda_handler(event(path="/plivo", body=body, headers=headers), None)
    assert result["statusCode"] == 200
    assert "GetDigits" in result["body"]


def test_lambda_unsupported_method_is_405(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    assert lambda_handler.lambda_handler(event(method="DELETE"), None)["statusCode"] == 405


def test_lambda_signed_state_callback_preserves_query_string(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    query = "route=browse&page=0"
    url = f"https://phone.example.org/twilio?{query}"
    params = {"Digits": "1"}
    body = urllib.parse.urlencode(params)
    signature = twilio_signature(url, params)
    result = lambda_handler.lambda_handler(
        event(query=query, body=body, headers={"x-twilio-signature": signature}),
        None,
    )
    assert result["statusCode"] == 200
    assert "Now playing" in result["body"]


def test_lambda_telnyx_path_valid_signature_returns_texml(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    _private, public_key = telnyx_keypair()
    monkeypatch.setenv("AUTH_TOKEN", public_key)
    timestamp = int(time.time())
    body = urllib.parse.urlencode({"Digits": "1"})
    result = lambda_handler.lambda_handler(
        event(path="/telnyx", body=body, headers=telnyx_signed_headers(body, timestamp)),
        None,
    )
    assert result["statusCode"] == 200
    root = ET.fromstring(result["body"])
    assert root.find("Gather") is not None
    assert root.find("GetDigits") is None


def test_lambda_telnyx_provider_environment_valid_signature(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    _private, public_key = telnyx_keypair()
    monkeypatch.setenv("AUTH_TOKEN", public_key)
    monkeypatch.setenv("PROVIDER", "telnyx")
    timestamp = int(time.time())
    body = ""
    result = lambda_handler.lambda_handler(
        event(path="/", method="GET", headers=telnyx_signed_headers(body, timestamp)),
        None,
    )
    assert result["statusCode"] == 200


def test_lambda_telnyx_invalid_expired_and_missing_signatures_return_403(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    _private, public_key = telnyx_keypair()
    monkeypatch.setenv("AUTH_TOKEN", public_key)
    timestamp = int(time.time())
    body = urllib.parse.urlencode({"Digits": "1"})
    valid_headers = telnyx_signed_headers(body, timestamp)
    invalid = dict(valid_headers)
    invalid["telnyx-signature-ed25519"] = valid_headers["telnyx-signature-ed25519"][:-2] + "AA"
    assert (
        lambda_handler.lambda_handler(event(path="/telnyx", body=body, headers=invalid), None)[
            "statusCode"
        ]
        == 403
    )

    old_timestamp = timestamp - 301
    old_headers = telnyx_signed_headers(body, old_timestamp)
    assert (
        lambda_handler.lambda_handler(event(path="/telnyx", body=body, headers=old_headers), None)[
            "statusCode"
        ]
        == 403
    )
    missing = event(path="/telnyx", body=body)
    assert lambda_handler.lambda_handler(missing, None)["statusCode"] == 403


def test_lambda_telnyx_deployment_rejects_twilio_hmac_with_public_key(monkeypatch: Any) -> None:
    install_manifest(monkeypatch)
    _private, public_key = telnyx_keypair()
    monkeypatch.setenv("AUTH_TOKEN", public_key)
    monkeypatch.setenv("PROVIDER", "telnyx")
    params = {"Digits": "1"}
    body = urllib.parse.urlencode(params)
    url = "https://phone.example.org/twilio"
    forged = twilio_signature(url, params)  # default test token, not the configured key
    assert (
        lambda_handler.lambda_handler(
            event(path="/twilio", body=body, headers={"x-twilio-signature": forged}), None
        )["statusCode"]
        == 403
    )

    signing = url + "".join(key + params[key] for key in sorted(params))
    digest = hmac.new(public_key.encode(), signing.encode(), hashlib.sha1).digest()
    public_key_hmac = base64.b64encode(digest).decode()
    assert (
        lambda_handler.lambda_handler(
            event(path="/twilio", body=body, headers={"x-twilio-signature": public_key_hmac}),
            None,
        )["statusCode"]
        == 403
    )
