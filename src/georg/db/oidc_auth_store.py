# SPDX-License-Identifier: AGPL-3.0-only
"""Database-backed OIDC single sign-on configuration, seeding, and history."""

import logging
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from georg.core.config import SECRET_PREFIX, GeorgConfig
from georg.core.errors import ConfigError
from georg.core.secrets import (
    DB_SECRET_PLACEHOLDER,
    SECRETS_KEY_ENV,
    SecretBox,
    load_secret_box,
)
from georg.core.settings import OidcAuthSnapshot
from georg.db.models import (
    OIDC_AUTH_VERSION_SOURCES,
    OidcAuthConfigRow,
    OidcAuthVersion,
)
from georg.db.repositories import NotFoundError, RepositoryError
from georg.db.types import utcnow

log = logging.getLogger(__name__)


class OidcAuthRepository:
    """Versioned singleton OIDC sign-in configuration and immutable history."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def row(self) -> OidcAuthConfigRow:
        row = self.session.get(OidcAuthConfigRow, 1)
        if row is None:
            row = OidcAuthConfigRow(id=1)
            self.session.add(row)
            self.session.flush()
        return row

    def seeded_at(self) -> datetime | None:
        row = self.session.get(OidcAuthConfigRow, 1)
        return row.seeded_at if row is not None else None

    def mark_seeded(self, at: datetime | None = None) -> datetime:
        row = self.row()
        when = at or utcnow()
        row.seeded_at = when
        row.updated_at = when
        self.session.flush()
        return when

    def get_version(self, version_id: int) -> OidcAuthVersion:
        row = self.session.get(OidcAuthVersion, version_id)
        if row is None:
            raise NotFoundError(f"OidcAuthVersion {version_id} not found")
        return row

    def current_version(self) -> OidcAuthVersion | None:
        current_id = self.row().current_version_id
        return self.get_version(current_id) if current_id is not None else None

    def versions(self) -> Sequence[OidcAuthVersion]:
        stmt = select(OidcAuthVersion).order_by(OidcAuthVersion.number.desc())
        return self.session.scalars(stmt).all()

    def next_version_number(self) -> int:
        highest = self.session.scalar(select(func.max(OidcAuthVersion.number)))
        return (highest or 0) + 1

    def decrypt_secrets(self, version_id: int, box: SecretBox | None = None) -> dict[str, str]:
        version = self.get_version(version_id)
        if version.secrets_ciphertext is None:
            return {}
        active_box = _require_box(box)
        return active_box.decrypt_oidc_auth(
            version.secrets_ciphertext, version_number=version.number
        )

    def save(
        self,
        *,
        enabled: bool,
        provider: str | None,
        issuer_url: str | None,
        client_id: str | None,
        client_secret_ref: str | None,
        org_id: str | None = None,
        secret: str | None = None,
        source: str = "ui",
        created_by: int | None = None,
        box: SecretBox | None = None,
        preserve_secrets: bool = True,
    ) -> OidcAuthVersion:
        """Append a new current version, encrypting `secret` when supplied.

        When `client_secret_ref` remains the stored-secret placeholder and no
        replacement secret is supplied, the current version's secrets are carried
        forward and re-encrypted under the new version's AAD.
        """
        if source not in OIDC_AUTH_VERSION_SOURCES:
            raise RepositoryError(f"unknown OIDC auth version source {source!r}")
        if provider is not None and provider not in ("georg", "custom"):
            raise RepositoryError(f"unknown OIDC provider {provider!r}")
        number = self.next_version_number()
        secrets: dict[str, str] = {}
        stored_ref = client_secret_ref
        if secret:
            stored_ref = DB_SECRET_PLACEHOLDER
            secrets = {"client_secret": secret}
        elif (
            preserve_secrets
            and client_secret_ref == DB_SECRET_PLACEHOLDER
            and (current := self.current_version()) is not None
            and current.client_secret_ref == DB_SECRET_PLACEHOLDER
        ):
            secrets = self.decrypt_secrets(current.id, box)
        ciphertext = (
            _require_box(box).encrypt_oidc_auth(secrets, version_number=number) if secrets else None
        )
        version = OidcAuthVersion(
            number=number,
            enabled=enabled,
            provider=provider,
            issuer_url=issuer_url,
            client_id=client_id,
            client_secret_ref=stored_ref,
            org_id=org_id,
            secrets_ciphertext=ciphertext,
            source=source,
            created_by=created_by,
        )
        self.session.add(version)
        self.session.flush()
        row = self.row()
        row.current_version_id = version.id
        row.updated_at = utcnow()
        self.session.flush()
        return version

    def restore(
        self,
        target_version_id: int,
        *,
        created_by: int | None = None,
        box: SecretBox | None = None,
    ) -> OidcAuthVersion:
        """Restore an older version by appending a copy as the new current version."""
        target = self.get_version(target_version_id)
        number = self.next_version_number()
        ciphertext = None
        if target.secrets_ciphertext is not None:
            secrets = self.decrypt_secrets(target.id, box)
            ciphertext = _require_box(box).encrypt_oidc_auth(secrets, version_number=number)
        version = OidcAuthVersion(
            number=number,
            enabled=target.enabled,
            provider=target.provider,
            issuer_url=target.issuer_url,
            client_id=target.client_id,
            client_secret_ref=target.client_secret_ref,
            org_id=target.org_id,
            secrets_ciphertext=ciphertext,
            source="restore",
            restored_from_version_id=target.id,
            created_by=created_by,
        )
        self.session.add(version)
        self.session.flush()
        row = self.row()
        row.current_version_id = version.id
        row.updated_at = utcnow()
        self.session.flush()
        return version

    def stamp_worked(self, version_id: int, *, at: datetime | None = None) -> bool:
        """Record a real verified sign-in on exactly `version_id`."""
        version = self.session.get(OidcAuthVersion, version_id)
        if version is None:
            return False
        when = at or utcnow()
        if version.last_worked_at is not None and when <= version.last_worked_at:
            return False
        version.last_worked_at = when
        self.session.flush()
        return True


def _require_box(box: SecretBox | None) -> SecretBox:
    active = box if box is not None else load_secret_box()
    if active is None:
        raise ConfigError(
            f"storing secrets in the database requires {SECRETS_KEY_ENV} to be configured"
        )
    return active


def seed_oidc_auth_from_toml(
    file_config: GeorgConfig,
    session: Session,
    *,
    box: SecretBox | None = None,
) -> bool:
    """Import `[oidc_auth]` into the singleton tables once on first startup.

    `env:NAME` references are preserved verbatim. Literal client secrets move into
    encrypted storage when a `SecretBox` is available; otherwise they remain as
    legacy TOML values with a warning naming the field, never its value. Returns
    True when the one-time seeding ran.
    """
    repo = OidcAuthRepository(session)
    if repo.seeded_at() is not None:
        warn_if_oidc_auth_toml_differs(file_config, session, box=box)
        return False

    active_box = box if box is not None else load_secret_box()
    auth = file_config.oidc_auth
    if auth is not None:
        if auth.enabled and (auth.issuer_url is None or auth.client_id is None):
            raise ConfigError(
                "TOML [oidc_auth] is enabled but missing issuer_url or client_id; "
                "fix or disable it before first startup completes the one-time import"
            )
        client_secret_ref = auth.client_secret
        secret = None
        if (
            client_secret_ref
            and not client_secret_ref.startswith(SECRET_PREFIX)
            and client_secret_ref != DB_SECRET_PLACEHOLDER
        ):
            if active_box is not None:
                secret = client_secret_ref
                client_secret_ref = DB_SECRET_PLACEHOLDER
            else:
                log.warning(
                    "TOML import: oidc_auth field 'client_secret' contains a literal secret; "
                    "stored unencrypted because %s is not set",
                    SECRETS_KEY_ENV,
                )
        repo.save(
            enabled=auth.enabled,
            provider=auth.provider,
            issuer_url=auth.issuer_url,
            client_id=auth.client_id,
            client_secret_ref=client_secret_ref,
            org_id=auth.org_id,
            secret=secret,
            source="toml_import",
            box=active_box,
            preserve_secrets=False,
        )
    repo.mark_seeded()
    log.info("imported oidc_auth from TOML into oidc_auth_versions")
    return True


def _secrets_match(
    toml_secret: str | None,
    current: OidcAuthVersion,
    repo: OidcAuthRepository,
    box: SecretBox | None,
) -> bool:
    """Compare client-secret provenance privately; never expose either value for logging."""
    stored = current.client_secret_ref
    if toml_secret is None or stored is None:
        return toml_secret is stored
    if toml_secret.startswith(SECRET_PREFIX) or stored.startswith(SECRET_PREFIX):
        return toml_secret == stored
    if stored == DB_SECRET_PLACEHOLDER:
        try:
            plaintext = repo.decrypt_secrets(current.id, box).get("client_secret")
        except ConfigError:
            return False
        return plaintext == toml_secret
    return toml_secret == stored


def warn_if_oidc_auth_toml_differs(
    file_config: GeorgConfig, session: Session, *, box: SecretBox | None = None
) -> None:
    """Warn when ignored TOML OIDC sign-in settings differ from the active DB version."""
    auth = file_config.oidc_auth
    if auth is None:
        return
    repo = OidcAuthRepository(session)
    current = repo.current_version()
    if current is None:
        log.warning(
            "TOML [oidc_auth] is ignored after initial import, but no database "
            "version is active; change sign-in in /admin/sign-in or with georg auth"
        )
        return
    changed: list[str] = []
    if auth.enabled != current.enabled:
        changed.append("enabled")
    if auth.provider != current.provider:
        changed.append("provider")
    if auth.issuer_url != current.issuer_url:
        changed.append("issuer_url")
    if auth.client_id != current.client_id:
        changed.append("client_id")
    if auth.org_id != current.org_id:
        changed.append("org_id")
    if not _secrets_match(auth.client_secret, current, repo, box):
        changed.append("client_secret")
    if changed:
        log.warning(
            "TOML [oidc_auth] differs from the database version in %s and is ignored; "
            "change sign-in in /admin/sign-in or with georg auth",
            ", ".join(changed),
        )


def oidc_auth_snapshot(session: Session) -> OidcAuthSnapshot | None:
    """The singleton state as a core snapshot, or None before one-time seeding."""
    repo = OidcAuthRepository(session)
    if repo.seeded_at() is None:
        return None
    current = repo.current_version()
    if current is None:
        return OidcAuthSnapshot(version_id=None)
    return OidcAuthSnapshot(
        version_id=current.id,
        enabled=current.enabled,
        provider=current.provider,
        issuer_url=current.issuer_url,
        client_id=current.client_id,
        client_secret_ref=current.client_secret_ref,
        org_id=current.org_id,
    )
