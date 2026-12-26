# SPDX-License-Identifier: AGPL-3.0-only
"""Constant-time Twilio and Plivo webhook signature verification."""

import base64
import hashlib
import hmac
import urllib.parse


def verify_twilio_signature(
    auth_token: str,
    full_url: str,
    post_params: dict[str, str],
    signature: str | None,
) -> bool:
    if not signature or not auth_token:
        return False
    signing = full_url
    for key in sorted(post_params):
        signing += key + post_params[key]
    digest = hmac.new(auth_token.encode(), signing.encode(), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode()
    return hmac.compare_digest(expected, signature)


def _first_values(pairs: list[tuple[str, str]]) -> dict[str, str]:
    values: dict[str, str] = {}
    for key, value in pairs:
        values.setdefault(key, value)
    return values


def canonical_plivo_query(query: str) -> str:
    params = _first_values(urllib.parse.parse_qsl(query, keep_blank_values=True))
    return "&".join(f"{key}={params[key]}" for key in sorted(params))


def canonical_plivo_params(params: dict[str, str]) -> str:
    return "".join(key + params[key] for key in sorted(params))


def plivo_base_string(full_url: str, method: str, params: dict[str, str]) -> str:
    split = urllib.parse.urlsplit(full_url)
    path = urllib.parse.unquote(split.path, errors="replace")
    base = urllib.parse.urlunsplit((split.scheme, split.netloc, path, "", ""))
    query = canonical_plivo_query(split.query)
    if method.upper() == "POST":
        if query or params:
            base += "?" + query
        if query and params:
            base += "."
        return base + canonical_plivo_params(params)
    return base + ("?" + query if query else "")


def verify_plivo_signature(
    auth_token: str,
    full_url: str,
    params: dict[str, str],
    nonce: str | None,
    signatures: str | None,
    method: str = "POST",
) -> bool:
    if not auth_token or not nonce or not signatures:
        return False
    signing = f"{plivo_base_string(full_url, method, params)}.{nonce}"
    digest = hmac.new(auth_token.encode(), signing.encode(), hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode()
    matched = False
    for candidate in signatures.split(","):
        candidate = candidate.strip()
        if candidate:
            matched = hmac.compare_digest(expected, candidate) or matched
    return matched


def normalized_headers(headers: dict[str, str]) -> dict[str, str]:
    return {key.lower(): value for key, value in headers.items()}


def verify_request(
    provider: str,
    auth_token: str,
    full_url: str,
    form_params: dict[str, str],
    headers: dict[str, str],
    method: str = "POST",
) -> bool:
    lower = normalized_headers(headers)
    if provider == "twilio":
        return verify_twilio_signature(
            auth_token,
            full_url,
            form_params,
            lower.get("x-twilio-signature"),
        )
    return verify_plivo_signature(
        auth_token,
        full_url,
        form_params,
        lower.get("x-plivo-signature-v3-nonce"),
        lower.get("x-plivo-signature-v3"),
        method,
    )
