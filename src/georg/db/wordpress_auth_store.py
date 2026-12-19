# SPDX-License-Identifier: AGPL-3.0-only
"""Database-backed WordPress single sign-on configuration, seeding, and history."""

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
from georg.core.settings import WordPressAuthSnapshot
from georg.db.models import (
    WORDPRESS_AUTH_VERSION_SOURCES,
    WordPressAuthConfigRow,
    WordPressAuthVersion,
)
from georg.db.repositories import NotFoundError, RepositoryError
from georg.db.types import utcnow

log = logging.getLogger(__name__)


class WordPressAuthRepository:
    """Versioned singleton WordPress sign-in configuration and immutable history."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def row(self) -> WordPressAuthConfigRow:
        row = self.session.get(WordPressAuthConfigRow, 1)
        if row is None:
            row = WordPressAuthConfigRow(id=1)
            self.session.add(row)
            self.session.flush()
        return row

    def seeded_at(self) -> datetime | None:
        row = self.session.get(WordPressAuthConfigRow, 1)
        return row.seeded_at if row is not None else None

    def mark_seeded(self, at: datetime | None = None) -> datetime:
        row = self.row()
        when = at or utcnow()
        row.seeded_at = when
        row.updated_at = when
        self.session.flush()
        return when

    def get_version(self, version_id: int) -> WordPressAuthVersion:
        row = self.session.get(WordPressAuthVersion, version_id)
        if row is None:
            raise NotFoundError(f"WordPressAuthVersion {version_id} not found")
        return row

    def current_version(self) -> WordPressAuthVersion | None:
        current_id = self.row().current_version_id
        return self.get_version(current_id) if current_id is not None else None

    def versions(self) -> Sequence[WordPressAuthVersion]:
        stmt = select(WordPressAuthVersion).order_by(WordPressAuthVersion.number.desc())
        return self.session.scalars(stmt).all()

    def next_version_number(self) -> int:
        highest = self.session.scalar(select(func.max(WordPressAuthVersion.number)))
        return (highest or 0) + 1

    def decrypt_secrets(self, version_id: int, box: SecretBox | None = None) -> dict[str, str]:
        version = self.get_version(version_id)
        if version.secrets_ciphertext is None:
            return {}
        active_box = _require_box(box)
        return active_box.decrypt_wordpress_auth(
            version.secrets_ciphertext, version_number=version.number
        )

    def save(
        self,
        *,
        enabled: bool,
        site_url: str | None,
        key_id: str | None,
        key_ref: str | None,
        allow_insecure_http: bool = False,
        secret: str | None = None,
        source: str = "ui",
        created_by: int | None = None,
        box: SecretBox | None = None,
        preserve_secrets: bool = True,
    ) -> WordPressAuthVersion:
        """Append a new current version, encrypting `secret` when supplied.

        When `key_ref` remains the stored-secret placeholder and no replacement secret
        is supplied, the current version's secrets are carried forward and re-encrypted
        under the new version's AAD.
        """
        if source not in WORDPRESS_AUTH_VERSION_SOURCES:
            raise RepositoryError(f"unknown WordPress auth version source {source!r}")
        number = self.next_version_number()
        secrets: dict[str, str] = {}
        stored_ref = key_ref
        if secret:
            stored_ref = DB_SECRET_PLACEHOLDER
            secrets = {"key": secret}
        elif (
            preserve_secrets
            and key_ref == DB_SECRET_PLACEHOLDER
            and (current := self.current_version()) is not None
            and current.key_ref == DB_SECRET_PLACEHOLDER
        ):
            secrets = self.decrypt_secrets(current.id, box)
        ciphertext = (
            _require_box(box).encrypt_wordpress_auth(secrets, version_number=number)
            if secrets
            else None
        )
        version = WordPressAuthVersion(
            number=number,
            enabled=enabled,
            site_url=site_url,
            key_id=key_id,
            key_ref=stored_ref,
            allow_insecure_http=allow_insecure_http,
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
    ) -> WordPressAuthVersion:
        """Restore an older version by appending a copy as the new current version."""
        target = self.get_version(target_version_id)
        number = self.next_version_number()
        ciphertext = None
        if target.secrets_ciphertext is not None:
            secrets = self.decrypt_secrets(target.id, box)
            ciphertext = _require_box(box).encrypt_wordpress_auth(secrets, version_number=number)
        version = WordPressAuthVersion(
            number=number,
            enabled=target.enabled,
            site_url=target.site_url,
            key_id=target.key_id,
            key_ref=target.key_ref,
            allow_insecure_http=target.allow_insecure_http,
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
        version = self.session.get(WordPressAuthVersion, version_id)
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


def seed_wordpress_auth_from_toml(
    file_config: GeorgConfig,
    session: Session,
    *,
    box: SecretBox | None = None,
) -> bool:
    """Import `[wordpress_auth]` into the singleton tables once on first startup.

    `env:NAME` references are preserved verbatim. Literal keys move into encrypted
    storage when a `SecretBox` is available; otherwise they remain as legacy TOML
    values with a warning naming the field, never its value. Returns True when the
    one-time seeding ran.
    """
    repo = WordPressAuthRepository(session)
    if repo.seeded_at() is not None:
        warn_if_wordpress_auth_toml_differs(file_config, session, box=box)
        return False

    active_box = box if box is not None else load_secret_box()
    auth = file_config.wordpress_auth
    if auth is not None:
        key_ref = auth.key
        secret = None
        if key_ref and not key_ref.startswith(SECRET_PREFIX) and key_ref != DB_SECRET_PLACEHOLDER:
            if active_box is not None:
                secret = key_ref
                key_ref = DB_SECRET_PLACEHOLDER
            else:
                log.warning(
                    "TOML import: wordpress_auth field 'key' contains a literal secret; "
                    "stored unencrypted because %s is not set",
                    SECRETS_KEY_ENV,
                )
        repo.save(
            enabled=auth.enabled,
            site_url=auth.site_url,
            key_id=auth.key_id,
            key_ref=key_ref,
            allow_insecure_http=auth.allow_insecure_http,
            secret=secret,
            source="toml_import",
            box=active_box,
            preserve_secrets=False,
        )
    repo.mark_seeded()
    log.info("imported wordpress_auth from TOML into wordpress_auth_versions")
    return True


def _keys_match(
    toml_key: str | None,
    current: WordPressAuthVersion,
    repo: WordPressAuthRepository,
    box: SecretBox | None,
) -> bool:
    """Compare key provenance privately; never expose either value for logging."""
    stored = current.key_ref
    if toml_key is None or stored is None:
        return toml_key is stored
    if toml_key.startswith(SECRET_PREFIX) or stored.startswith(SECRET_PREFIX):
        return toml_key == stored
    if stored == DB_SECRET_PLACEHOLDER:
        try:
            plaintext = repo.decrypt_secrets(current.id, box).get("key")
        except ConfigError:
            return False
        return plaintext == toml_key
    return toml_key == stored


def warn_if_wordpress_auth_toml_differs(
    file_config: GeorgConfig, session: Session, *, box: SecretBox | None = None
) -> None:
    """Warn when ignored TOML WordPress sign-in settings differ from the active DB version."""
    auth = file_config.wordpress_auth
    if auth is None:
        return
    repo = WordPressAuthRepository(session)
    current = repo.current_version()
    if current is None:
        log.warning(
            "TOML [wordpress_auth] is ignored after initial import, but no database "
            "version is active; change sign-in in /admin/sign-in or with georg auth"
        )
        return
    changed: list[str] = []
    if auth.enabled != current.enabled:
        changed.append("enabled")
    if auth.site_url != current.site_url:
        changed.append("site_url")
    if auth.key_id != current.key_id:
        changed.append("key_id")
    if auth.allow_insecure_http != current.allow_insecure_http:
        changed.append("allow_insecure_http")
    if not _keys_match(auth.key, current, repo, box):
        changed.append("key")
    if changed:
        log.warning(
            "TOML [wordpress_auth] differs from the database version in %s and is ignored; "
            "change sign-in in /admin/sign-in or with georg auth",
            ", ".join(changed),
        )


def wordpress_auth_snapshot(session: Session) -> WordPressAuthSnapshot | None:
    """The singleton state as a core snapshot, or None before one-time seeding."""
    repo = WordPressAuthRepository(session)
    if repo.seeded_at() is None:
        return None
    current = repo.current_version()
    if current is None:
        return WordPressAuthSnapshot(version_id=None)
    return WordPressAuthSnapshot(
        version_id=current.id,
        enabled=current.enabled,
        site_url=current.site_url,
        key_id=current.key_id,
        key_ref=current.key_ref,
        allow_insecure_http=current.allow_insecure_http,
    )
