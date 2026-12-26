# SPDX-License-Identifier: AGPL-3.0-only
"""Signature verification and Lambda Function URL tests."""

import base64
import hashlib
import hmac
import json
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

from georg.dial_a_sermon import lambda_handler
from georg.dial_a_sermon.manifest import parse_manifest
from georg.dial_a_sermon.signatures import (
    canonical_plivo_params,
    verify_plivo_signature,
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
    digest = hmac.new(TOKEN.encode(), f"{canonical}.example-nonce".encode(), hashlib.sha256).digest()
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
