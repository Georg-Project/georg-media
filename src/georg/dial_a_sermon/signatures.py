# SPDX-License-Identifier: AGPL-3.0-only
"""Webhook signature verification for supported telephony providers."""

import base64
import binascii
import hashlib
import hmac
import time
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


_ED_Q = 2**255 - 19
_ED_L = 2**252 + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, _ED_Q - 2, _ED_Q)) % _ED_Q
_ED_I = pow(2, (_ED_Q - 1) // 4, _ED_Q)
_ED_B = (
    15112221349535400772501151409588531511454012693041857206046113283949847762202,
    46316835694926478169428394003475163141307993866256225615783033603165251855960,
)
_ED_IDENTITY = (0, 1)


def _ed_inverse(value: int) -> int:
    return pow(value, _ED_Q - 2, _ED_Q)


def _ed_add(first: tuple[int, int], second: tuple[int, int]) -> tuple[int, int]:
    x1, y1 = first
    x2, y2 = second
    product = _ED_D * x1 * x2 * y1 * y2
    x3 = ((x1 * y2 + x2 * y1) * _ed_inverse(1 + product)) % _ED_Q
    y3 = ((y1 * y2 + x1 * x2) * _ed_inverse(1 - product)) % _ED_Q
    return x3, y3


def _ed_extended_add(
    first: tuple[int, int, int, int], second: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = first
    x2, y2, z2, t2 = second
    a = (x1 * x2) % _ED_Q
    b = (y1 * y2) % _ED_Q
    c = (_ED_D * t1 * t2) % _ED_Q
    d = (z1 * z2) % _ED_Q
    e = ((x1 + y1) * (x2 + y2) - a - b) % _ED_Q
    f = (d - c) % _ED_Q
    g = (d + c) % _ED_Q
    h = (b + a) % _ED_Q
    return (e * f) % _ED_Q, (g * h) % _ED_Q, (f * g) % _ED_Q, (e * h) % _ED_Q


def _ed_extended_double(
    point: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    x, y, z, _t = point
    a = (x * x) % _ED_Q
    b = (y * y) % _ED_Q
    c = (2 * z * z) % _ED_Q
    d = -a % _ED_Q
    e = ((x + y) * (x + y) - a - b) % _ED_Q
    g = (d + b) % _ED_Q
    f = (g - c) % _ED_Q
    h = (d - b) % _ED_Q
    return (e * f) % _ED_Q, (g * h) % _ED_Q, (f * g) % _ED_Q, (e * h) % _ED_Q


def _ed_extended_affine(point: tuple[int, int, int, int]) -> tuple[int, int]:
    x, y, z, _t = point
    inverse = _ed_inverse(z)
    return (x * inverse) % _ED_Q, (y * inverse) % _ED_Q


def _ed_extended(point: tuple[int, int]) -> tuple[int, int, int, int]:
    x, y = point
    return x, y, 1, (x * y) % _ED_Q


def _ed_multiply(point: tuple[int, int], scalar: int) -> tuple[int, int]:
    result = _ed_extended(_ED_IDENTITY)
    addend = _ed_extended(point)
    while scalar:
        if scalar & 1:
            result = _ed_extended_add(result, addend)
        addend = _ed_extended_double(addend)
        scalar >>= 1
    return _ed_extended_affine(result)


def _ed_decode_point(encoded: bytes) -> tuple[int, int] | None:
    if len(encoded) != 32:
        return None
    encoded_integer = int.from_bytes(encoded, "little")
    y = encoded_integer & ((1 << 255) - 1)
    sign = encoded_integer >> 255
    if y >= _ED_Q:
        return None
    denominator = (_ED_D * y * y + 1) % _ED_Q
    xx = ((y * y - 1) * _ed_inverse(denominator)) % _ED_Q
    x = pow(xx, (_ED_Q + 3) // 8, _ED_Q)
    if (x * x - xx) % _ED_Q:
        x = (x * _ED_I) % _ED_Q
    if (x * x - xx) % _ED_Q:
        return None
    if x == 0 and sign:
        return None
    if x & 1 != sign:
        x = _ED_Q - x
    return x, y


def verify_ed25519(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify one strict canonical RFC 8032 Ed25519 signature in pure Python."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    encoded_r = signature[:32]
    encoded_a = public_key
    scalar_s = int.from_bytes(signature[32:], "little")
    if scalar_s >= _ED_L:
        return False
    point_r = _ed_decode_point(encoded_r)
    point_a = _ed_decode_point(encoded_a)
    if point_r is None or point_a is None:
        return False
    digest = hashlib.sha512(encoded_r + encoded_a + message).digest()
    scalar_h = int.from_bytes(digest, "little") % _ED_L
    left = _ed_multiply(_ED_B, scalar_s)
    right = _ed_add(point_r, _ed_multiply(point_a, scalar_h))
    return left == right


def verify_telnyx_signature(
    public_key_b64: str,
    raw_body: str,
    timestamp: str | None,
    signature_b64: str | None,
    *,
    now: float | None = None,
    tolerance_seconds: int = 300,
) -> bool:
    if not public_key_b64 or not timestamp or not signature_b64 or tolerance_seconds < 0:
        return False
    if not timestamp.isdigit():
        return False
    current = time.time() if now is None else now
    if abs(current - int(timestamp)) > tolerance_seconds:
        return False
    try:
        public_key = base64.b64decode(public_key_b64.encode(), validate=True)
        signature = base64.b64decode(signature_b64.encode(), validate=True)
    except (ValueError, binascii.Error, UnicodeEncodeError):
        return False
    message = f"{timestamp}|{raw_body}".encode()
    return verify_ed25519(public_key, message, signature)


def verify_request(
    provider: str,
    auth_token: str,
    full_url: str,
    form_params: dict[str, str],
    headers: dict[str, str],
    method: str = "POST",
    raw_body: str = "",
) -> bool:
    lower = normalized_headers(headers)
    if provider == "twilio":
        return verify_twilio_signature(
            auth_token,
            full_url,
            form_params,
            lower.get("x-twilio-signature"),
        )
    if provider == "telnyx":
        return verify_telnyx_signature(
            auth_token,
            raw_body,
            lower.get("telnyx-timestamp"),
            lower.get("telnyx-signature-ed25519"),
        )
    return verify_plivo_signature(
        auth_token,
        full_url,
        form_params,
        lower.get("x-plivo-signature-v3-nonce"),
        lower.get("x-plivo-signature-v3"),
        method,
    )
