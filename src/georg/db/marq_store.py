# SPDX-License-Identifier: AGPL-3.0-only
"""Encrypted singleton Marq integration settings without a schema change.

The whole configuration is stored as one encrypted JSON blob in the existing
`setting_overrides` table under the reserved `marq.config` key. Configuration
assembly filters that reserved key out before applying ordinary TOML overrides.
"""

import base64
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from georg.core.errors import ConfigError
from georg.core.secrets import SECRETS_KEY_ENV, SecretBox, load_secret_box
from georg.db.models import SettingOverride
from georg.db.types import utcnow

MARQ_SETTINGS_KEY: Final = "marq.config"
MARQ_TOKEN_MODES: Final = ("account", "user")
MARQ_DPIS: Final = ("72", "150", "300")

TokenMode = Literal["account", "user"]
Dpi = Literal["72", "150", "300"]


@dataclass(frozen=True)
class MarqSettings:
    enabled: bool = False
    client_id: str | None = None
    client_secret: str | None = None
    token_mode: TokenMode = "account"
    folder_id: str | None = None
    dpi: Dpi = "150"
    access_token: str | None = None
    refresh_token: str | None = None
    expires_at: datetime | None = None

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def authorized(self) -> bool:
        return bool(self.access_token and self.refresh_token)


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def validate_settings(settings: MarqSettings) -> MarqSettings:
    token_mode = settings.token_mode
    if token_mode not in MARQ_TOKEN_MODES:
        raise ConfigError(f"unknown Marq token mode {token_mode!r}")
    dpi = settings.dpi
    if dpi not in MARQ_DPIS:
        raise ConfigError(f"unknown Marq export DPI {dpi!r}")
    expires_at = settings.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return replace(
        settings,
        client_id=_clean(settings.client_id),
        client_secret=_clean(settings.client_secret),
        folder_id=_clean(settings.folder_id),
        access_token=_clean(settings.access_token),
        refresh_token=_clean(settings.refresh_token),
        expires_at=expires_at,
    )


def _require_box(box: SecretBox | None) -> SecretBox:
    active = box if box is not None else load_secret_box()
    if active is None:
        raise ConfigError(
            f"storing Marq settings in the database requires {SECRETS_KEY_ENV} to be configured"
        )
    return active


def _encode_time(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _decode_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _pack(settings: MarqSettings) -> dict[str, str]:
    out: dict[str, str] = {
        "enabled": "true" if settings.enabled else "false",
        "token_mode": settings.token_mode,
        "dpi": settings.dpi,
    }
    for key, value in (
        ("client_id", settings.client_id),
        ("client_secret", settings.client_secret),
        ("folder_id", settings.folder_id),
        ("access_token", settings.access_token),
        ("refresh_token", settings.refresh_token),
        ("expires_at", _encode_time(settings.expires_at)),
    ):
        if value:
            out[key] = value
    return out


def _unpack(data: dict[str, str]) -> MarqSettings:
    token_mode = data.get("token_mode", "account")
    dpi = data.get("dpi", "150")
    return validate_settings(
        MarqSettings(
            enabled=data.get("enabled") == "true",
            client_id=data.get("client_id"),
            client_secret=data.get("client_secret"),
            token_mode=cast(TokenMode, token_mode),
            folder_id=data.get("folder_id"),
            dpi=cast(Dpi, dpi),
            access_token=data.get("access_token"),
            refresh_token=data.get("refresh_token"),
            expires_at=_decode_time(data.get("expires_at")),
        )
    )


class MarqRepository:
    """Encrypted singleton Marq configuration in `setting_overrides`."""

    def __init__(self, session: Session, *, box: SecretBox | None = None) -> None:
        self.session = session
        self.box = box

    def row(self) -> SettingOverride | None:
        return self.session.get(SettingOverride, MARQ_SETTINGS_KEY)

    def load(self) -> MarqSettings:
        row = self.row()
        if row is None:
            return MarqSettings()
        value: Any = row.value
        if not isinstance(value, dict) or not isinstance(value.get("ciphertext"), str):
            raise ConfigError("stored Marq settings have unexpected structure")
        try:
            blob = base64.urlsafe_b64decode(value["ciphertext"].encode("ascii"))
        except (ValueError, UnicodeEncodeError) as exc:
            raise ConfigError("stored Marq settings are not valid base64") from exc
        return _unpack(_require_box(self.box).decrypt_marq(blob))

    def save(self, settings: MarqSettings, *, updated_by: int | None = None) -> MarqSettings:
        """Atomically replace the singleton encrypted settings blob."""
        settings = validate_settings(settings)
        ciphertext = _require_box(self.box).encrypt_marq(_pack(settings))
        if ciphertext is None:
            raise ConfigError("Marq settings encryption produced no ciphertext")
        encoded = base64.urlsafe_b64encode(ciphertext).decode("ascii")
        row = self.row()
        value = {"version": 1, "ciphertext": encoded}
        if row is None:
            row = SettingOverride(key=MARQ_SETTINGS_KEY, value=value, updated_by=updated_by)
            self.session.add(row)
        else:
            row.value = value
            row.updated_by = updated_by
            row.updated_at = utcnow()
        self.session.flush()
        return settings

    def save_tokens(
        self,
        *,
        access_token: str,
        refresh_token: str,
        expires_at: datetime | None,
        expected_refresh_token: str | None = None,
        updated_by: int | None = None,
    ) -> MarqSettings:
        """Atomically persist rotated OAuth tokens before the client may use them.

        Marq invalidates the prior token pair as soon as a refresh succeeds, so the
        replacement pair is written as one singleton-row update inside the caller's
        transaction. No partial token state is ever committed by this method.
        """
        current = self.load()
        if expected_refresh_token is not None and current.refresh_token != expected_refresh_token:
            raise ConfigError("Marq connection changed while tokens were being refreshed")
        return self.save(
            replace(
                current,
                access_token=access_token,
                refresh_token=refresh_token,
                expires_at=expires_at,
            ),
            updated_by=updated_by,
        )

    def clear_tokens(self, *, updated_by: int | None = None) -> MarqSettings:
        current = self.load()
        return self.save(
            replace(current, access_token=None, refresh_token=None, expires_at=None),
            updated_by=updated_by,
        )

    def delete(self) -> bool:
        row = self.row()
        if row is None:
            return False
        self.session.delete(row)
        self.session.flush()
        return True


def marq_configured(session: Session) -> bool:
    """Cheap existence check used to avoid decrypting settings unnecessarily."""
    return (
        session.scalar(select(SettingOverride.key).where(SettingOverride.key == MARQ_SETTINGS_KEY))
        is not None
    )
