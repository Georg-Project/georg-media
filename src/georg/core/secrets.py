# SPDX-License-Identifier: AGPL-3.0-only
"""AES-256-GCM encryption and runtime resolution for database-stored module secrets.

Ciphertext layout:
    byte 0:      format version (0x01)
    bytes 1..12: random 96-bit nonce
    bytes 13..:  AES-256-GCM ciphertext + 128-bit authentication tag

Additional authenticated data (AAD) binds each blob to `(module_config_id, version_number)`
so ciphertext cannot be transplanted across modules or versions.

Master keys come from `$GEORG_SECRETS_KEY` (or the file at `$GEORG_SECRETS_KEY_FILE`),
separate from `$GEORG_SECRET_KEY` (web session signing). A comma-separated list of keys
is accepted for rotation: the first key encrypts new versions, and every key is tried on
decryption.
"""

import base64
import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from georg.core.config import resolve_secret
from georg.core.errors import ConfigError

SECRETS_KEY_ENV: Final = "GEORG_SECRETS_KEY"
SECRETS_KEY_FILE_ENV: Final = "GEORG_SECRETS_KEY_FILE"
DB_SECRET_PREFIX: Final = "dbsecret:"
DB_SECRET_PLACEHOLDER: Final = "dbsecret:"
"""Placeholder stored in `options_json` for a secret field encrypted in `secrets_ciphertext`."""
FORMAT_VERSION: Final = 0x01
NONCE_BYTES: Final = 12
KEY_BYTES: Final = 32

SecretResolver = Callable[[str], str]

MODULE_SECRET_FIELDS: Final[dict[str, tuple[str, ...]]] = {
    "google_drive": ("credentials_json",),
    "google_drive_upload": ("credentials_json",),
    "wordpress": ("key",),
    "sftp": ("password", "key_passphrase", "private_key"),
}
"""Option fields whose literal values are stored encrypted in `module_config_versions`."""


def generate_key() -> str:
    """Return a fresh URL-safe base64-encoded 256-bit key."""
    return base64.urlsafe_b64encode(os.urandom(KEY_BYTES)).decode("ascii")


def _decode_key(token: str) -> bytes:
    cleaned = token.strip()
    if not cleaned:
        raise ConfigError(f"{SECRETS_KEY_ENV} contains an empty key entry")
    padded = cleaned + "=" * (-len(cleaned) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise ConfigError(f"{SECRETS_KEY_ENV}: invalid base64url key") from exc
    if len(raw) != KEY_BYTES:
        raise ConfigError(f"{SECRETS_KEY_ENV}: expected {KEY_BYTES}-byte key, got {len(raw)} bytes")
    return raw


def parse_keys(raw: str) -> tuple[bytes, ...]:
    """Parse one key or a comma-separated list of keys for rotation."""
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise ConfigError(f"{SECRETS_KEY_ENV} is empty")
    return tuple(_decode_key(part) for part in parts)


def _aad(module_config_id: int, version_number: int) -> bytes:
    return f"georg:module_config:{module_config_id}:v{version_number}".encode()


class SecretBox:
    """Encrypts and decrypts per-version module secret maps with AES-256-GCM."""

    def __init__(self, keys: tuple[bytes, ...]) -> None:
        if not keys:
            raise ConfigError("SecretBox requires at least one key")
        for key in keys:
            if len(key) != KEY_BYTES:
                raise ConfigError(f"expected {KEY_BYTES}-byte key, got {len(key)} bytes")
        self._keys = keys

    @classmethod
    def from_raw(cls, raw: str) -> "SecretBox":
        return cls(parse_keys(raw))

    def encrypt(
        self,
        secrets: Mapping[str, str],
        *,
        module_config_id: int,
        version_number: int,
    ) -> bytes | None:
        """Encrypt `secrets` bound to `(module_config_id, version_number)`.

        Returns None when `secrets` is empty so versions without DB-stored secrets
        stay NULL.
        """
        if not secrets:
            return None
        payload = json.dumps(
            dict(secrets), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        nonce = os.urandom(NONCE_BYTES)
        aad = _aad(module_config_id, version_number)
        ciphertext = AESGCM(self._keys[0]).encrypt(nonce, payload, aad)
        return bytes([FORMAT_VERSION]) + nonce + ciphertext

    def decrypt(
        self,
        blob: bytes,
        *,
        module_config_id: int,
        version_number: int,
    ) -> dict[str, str]:
        """Decrypt a blob produced by `encrypt`, trying every configured key."""
        if len(blob) <= 1 + NONCE_BYTES:
            raise ConfigError("stored module secrets are truncated or corrupted")
        if blob[0] != FORMAT_VERSION:
            raise ConfigError(f"unsupported secret format version {blob[0]}")
        nonce = blob[1 : 1 + NONCE_BYTES]
        ciphertext = blob[1 + NONCE_BYTES :]
        aad = _aad(module_config_id, version_number)
        for key in self._keys:
            try:
                plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
            except InvalidTag:
                continue
            data = json.loads(plaintext.decode("utf-8"))
            if not isinstance(data, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in data.items()
            ):
                raise ConfigError("stored module secrets have unexpected structure")
            return data
        raise ConfigError(
            "cannot decrypt stored module secrets; check GEORG_SECRETS_KEY or key rotation"
        )


def load_secret_box(environ: Mapping[str, str] | None = None) -> SecretBox | None:
    """Load `SecretBox` from `$GEORG_SECRETS_KEY` or `$GEORG_SECRETS_KEY_FILE`.

    Returns None when neither is configured (TOML/`env:NAME` configs still work).
    """
    env = os.environ if environ is None else environ
    raw = env.get(SECRETS_KEY_ENV, "").strip()
    if raw:
        return SecretBox.from_raw(raw)
    file_path = env.get(SECRETS_KEY_FILE_ENV, "").strip()
    if not file_path:
        return None
    try:
        content = Path(file_path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(f"{SECRETS_KEY_FILE_ENV}: cannot read {file_path}: {exc}") from exc
    return SecretBox.from_raw(content)


def db_secret_ref(version_id: int, field: str) -> str:
    """Opaque option placeholder referencing an encrypted secret on `version_id`."""
    return f"{DB_SECRET_PREFIX}{version_id}:{field}"


def parse_db_secret_ref(value: str) -> tuple[int, str] | None:
    """Parse `dbsecret:<version_id>:<field>`, or return None if not a DB secret ref."""
    if not value.startswith(DB_SECRET_PREFIX):
        return None
    rest = value.removeprefix(DB_SECRET_PREFIX)
    vid_str, sep, field = rest.partition(":")
    if not sep or not field or not vid_str.isdigit():
        raise ConfigError(f"malformed stored secret reference {value!r}")
    return int(vid_str), field


def is_db_secret_ref(value: object) -> bool:
    return isinstance(value, str) and value.startswith(DB_SECRET_PREFIX)


def resolve_with(value: str, resolver: SecretResolver | None = None) -> str:
    """Resolve `value` using `resolver` if given, else `resolve_secret`."""
    if resolver is not None:
        return resolver(value)
    if is_db_secret_ref(value):
        raise ConfigError(f"cannot resolve database secret {value!r} without a secret resolver")
    return resolve_secret(value)
