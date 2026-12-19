# SPDX-License-Identifier: AGPL-3.0-only
"""Verification and session state for optional WordPress browser sign-in."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

from georg.modules.outputs.wordpress_signing import decode_secret

AUTH_ALGORITHM = "GEORG-AUTH-SHA256"
AUTH_VERSION = 1
AUTH_LIFETIME = 60
AUTH_STATE = "wordpress_auth_state"
AUTH_USED = "wordpress_auth_used"
AUTH_ROLE = "wordpress_role"
AUTH_WP_USER = "wordpress_user_id"
AUTH_CHECKED = "wordpress_role_checked"
AUTH_SITE = "wordpress_auth_site"
AUTH_DISPLAY_NAME = "wordpress_display_name"


@dataclass(frozen=True)
class WordPressAssertion:
    wp_user_id: int
    login: str
    display_name: str
    email: str
    role: str
    issued_at: int
    expires_at: int
    state: str
    return_url: str
    jti: str


def _b64decode(value: str) -> bytes:
    if not value or any(
        c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for c in value
    ):
        raise ValueError("invalid assertion encoding")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def sign_assertion(payload: dict[str, Any], *, key_id: str, secret: str) -> str:
    """Sign an assertion payload in the bridge's format."""
    body = {"v": AUTH_VERSION, "kid": key_id, **payload}
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    payload_text = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    raw_secret = decode_secret(secret)
    message = f"{AUTH_ALGORITHM}\n{key_id}\n{payload_text}".encode()
    signature = hmac.new(raw_secret, message, hashlib.sha256).hexdigest()
    return f"{payload_text}.{signature}"


def verify_assertion(
    assertion: str,
    *,
    key_id: str,
    secret: str,
    now: int | None = None,
) -> WordPressAssertion:
    """Verify a bridge assertion without contacting WordPress."""
    try:
        payload_text, signature = assertion.split(".", 1)
        payload = json.loads(_b64decode(payload_text))
        if not isinstance(payload, dict) or len(signature) != 64:
            raise ValueError
        raw_secret = decode_secret(secret)
        message = f"{AUTH_ALGORITHM}\n{key_id}\n{payload_text}".encode()
        expected = hmac.new(raw_secret, message, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("invalid assertion signature")
        if payload.get("v") != AUTH_VERSION or payload.get("kid") != key_id:
            raise ValueError("unsupported assertion")
        # Bridge 0.5.0 sign-in assertions predate aud and are still accepted here;
        # a present but wrong audience (notably georg_sign_out) is not.
        if payload.get("aud", "georg_sign_in") != "georg_sign_in":
            raise ValueError("wrong assertion audience")
        fields = ("wp_user_id", "iat", "exp")
        if not all(isinstance(payload.get(field), int) for field in fields):
            raise ValueError("invalid assertion times")
        string_fields = ("login", "display_name", "email", "role", "state", "return", "jti")
        if not all(isinstance(payload.get(field), str) for field in string_fields):
            raise ValueError("invalid assertion fields")
        if payload["role"] not in {"none", "viewer", "reviewer", "admin"}:
            raise ValueError("invalid assertion role")
        current = int(time.time()) if now is None else now
        if payload["exp"] <= current or payload["exp"] - payload["iat"] > AUTH_LIFETIME + 5:
            raise ValueError("assertion expired")
        return WordPressAssertion(
            wp_user_id=payload["wp_user_id"],
            login=payload["login"],
            display_name=payload["display_name"],
            email=payload["email"],
            role=payload["role"],
            issued_at=payload["iat"],
            expires_at=payload["exp"],
            state=payload["state"],
            return_url=payload["return"],
            jti=payload["jti"],
        )
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError("invalid WordPress assertion") from exc


def verify_sign_out_assertion(
    assertion: str,
    *,
    key_id: str,
    secret: str,
    now: int | None = None,
) -> dict[str, Any]:
    """Verify a sign-out assertion as the bridge does (used in round-trip tests)."""
    try:
        payload_text, signature = assertion.split(".", 1)
        payload = json.loads(_b64decode(payload_text))
        if not isinstance(payload, dict) or len(signature) != 64:
            raise ValueError
        raw_secret = decode_secret(secret)
        message = f"{AUTH_ALGORITHM}\n{key_id}\n{payload_text}".encode()
        expected = hmac.new(raw_secret, message, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("invalid assertion signature")
        if (
            payload.get("v") != AUTH_VERSION
            or payload.get("kid") != key_id
            or payload.get("aud") != "georg_sign_out"
        ):
            raise ValueError("unsupported assertion")
        if not isinstance(payload.get("iat"), int) or not isinstance(payload.get("exp"), int):
            raise ValueError("invalid assertion times")
        if not isinstance(payload.get("return"), str) or not isinstance(payload.get("jti"), str):
            raise ValueError("invalid assertion fields")
        if not isinstance(payload.get("wp_user_id"), int):
            raise ValueError("invalid assertion user")
        current = int(time.time()) if now is None else now
        if payload["exp"] <= current or payload["exp"] - payload["iat"] > AUTH_LIFETIME + 5:
            raise ValueError("assertion expired")
        return payload
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError("invalid WordPress sign-out assertion") from exc


def valid_return_url(return_url: str, base_url: str) -> bool:
    """Accept only a same-origin absolute URL under the configured Georg base URL."""
    base, target = urlsplit(base_url), urlsplit(return_url)
    return (
        base.scheme in {"http", "https"}
        and target.scheme == base.scheme
        and target.netloc == base.netloc
        and target.path.startswith(base.path.rstrip("/") + "/")
    )


def sign_in_url(site_url: str, *, state: str, return_url: str, key_id: str) -> str:
    """Build the bridge's browser endpoint URL."""
    parsed = urlsplit(site_url)
    path = parsed.path.rstrip("/") + "/wp-admin/admin-post.php"
    query = urlencode(
        {"action": "georg_sign_in", "state": state, "return": return_url, "key_id": key_id}
    )
    return urlunsplit((parsed.scheme, parsed.netloc, path, query, ""))


def sign_out_url(
    site_url: str,
    *,
    return_url: str,
    key_id: str,
    secret: str,
    wp_user_id: int,
    now: int | None = None,
) -> str:
    """Build the bridge's browser sign-out URL with a short-lived signed request."""
    issued = int(time.time()) if now is None else now
    assertion = sign_assertion(
        {
            "aud": "georg_sign_out",
            "iat": issued,
            "exp": issued + AUTH_LIFETIME,
            "return": return_url,
            "wp_user_id": wp_user_id,
            "jti": secrets.token_urlsafe(16),
        },
        key_id=key_id,
        secret=secret,
    )
    parsed = urlsplit(site_url)
    path = parsed.path.rstrip("/") + "/wp-admin/admin-post.php"
    query = urlencode({"action": "georg_sign_out", "assertion": assertion})
    return urlunsplit((parsed.scheme, parsed.netloc, path, query, ""))


def new_state() -> str:
    return secrets.token_urlsafe(32)


def assertion_payload(assertion: WordPressAssertion) -> dict[str, Any]:
    return {
        "wp_user_id": assertion.wp_user_id,
        "login": assertion.login,
        "display_name": assertion.display_name,
        "email": assertion.email,
        "role": assertion.role,
        "issued_at": assertion.issued_at,
        "expires_at": assertion.expires_at,
    }
