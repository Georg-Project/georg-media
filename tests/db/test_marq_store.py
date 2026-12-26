# SPDX-License-Identifier: AGPL-3.0-only
"""Encrypted Marq settings persistence tests."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine

from georg.core.errors import ConfigError
from georg.core.secrets import SecretBox, generate_key
from georg.db.engine import session_factory
from georg.db.marq_store import MARQ_SETTINGS_KEY, MarqRepository, MarqSettings
from georg.db.models import SettingOverride
from georg.transfer import _scrub_secrets


def box() -> SecretBox:
    return SecretBox.from_raw(generate_key())


def test_default_settings_when_absent(engine: Engine) -> None:
    with session_factory(engine)() as session:
        settings = MarqRepository(session, box=box()).load()
    assert settings == MarqSettings()
    assert not settings.enabled
    assert not settings.authorized


def test_save_and_load_encrypted_settings(engine: Engine) -> None:
    secret_box = box()
    expires = datetime(2026, 1, 4, 12, 0, tzinfo=UTC)
    with session_factory(engine).begin() as session:
        saved = MarqRepository(session, box=secret_box).save(
            MarqSettings(
                enabled=True,
                client_id="client-1",
                client_secret="secret-1",
                token_mode="user",
                folder_id="folder-1",
                dpi="300",
                access_token="access-1",
                refresh_token="refresh-1",
                expires_at=expires,
            ),
            updated_by=None,
        )
        assert saved.enabled
    with session_factory(engine)() as session:
        row = session.get(SettingOverride, MARQ_SETTINGS_KEY)
        assert row is not None
        encoded = str(row.value)
        for plaintext in ("client-1", "secret-1", "access-1", "refresh-1", "folder-1"):
            assert plaintext not in encoded
        loaded = MarqRepository(session, box=secret_box).load()
    assert loaded.enabled
    assert loaded.client_id == "client-1"
    assert loaded.client_secret == "secret-1"
    assert loaded.token_mode == "user"
    assert loaded.folder_id == "folder-1"
    assert loaded.dpi == "300"
    assert loaded.access_token == "access-1"
    assert loaded.refresh_token == "refresh-1"
    assert loaded.expires_at == expires


def test_save_tokens_rotates_whole_pair_atomically(engine: Engine) -> None:
    secret_box = box()
    sessions = session_factory(engine)
    with sessions.begin() as session:
        MarqRepository(session, box=secret_box).save(
            MarqSettings(
                enabled=True,
                client_id="client-1",
                client_secret="secret-1",
                access_token="access-1",
                refresh_token="refresh-1",
            )
        )
    new_expiry = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    with sessions.begin() as session:
        MarqRepository(session, box=secret_box).save_tokens(
            access_token="access-2", refresh_token="refresh-2", expires_at=new_expiry
        )
    with sessions() as session:
        loaded = MarqRepository(session, box=secret_box).load()
    assert loaded.access_token == "access-2"
    assert loaded.refresh_token == "refresh-2"
    assert loaded.expires_at == new_expiry
    assert loaded.client_id == "client-1"
    assert loaded.client_secret == "secret-1"
    assert loaded.enabled


def test_save_tokens_rejects_stale_refresh_grant(engine: Engine) -> None:
    secret_box = box()
    sessions = session_factory(engine)
    with sessions.begin() as session:
        repo = MarqRepository(session, box=secret_box)
        repo.save(
            MarqSettings(
                enabled=True,
                client_id="client-1",
                client_secret="secret-1",
                access_token="access-1",
                refresh_token="refresh-1",
            )
        )
        repo.clear_tokens()
        with pytest.raises(ConfigError, match="connection changed"):
            repo.save_tokens(
                access_token="access-2",
                refresh_token="refresh-2",
                expires_at=None,
                expected_refresh_token="refresh-1",
            )
    with sessions() as session:
        loaded = MarqRepository(session, box=secret_box).load()
    assert not loaded.authorized


def test_clear_tokens_keeps_client_configuration(engine: Engine) -> None:
    secret_box = box()
    sessions = session_factory(engine)
    with sessions.begin() as session:
        repo = MarqRepository(session, box=secret_box)
        repo.save(
            MarqSettings(
                enabled=True,
                client_id="client-1",
                client_secret="secret-1",
                access_token="access-1",
                refresh_token="refresh-1",
            )
        )
        repo.clear_tokens()
    with sessions() as session:
        loaded = MarqRepository(session, box=secret_box).load()
    assert loaded.configured
    assert not loaded.authorized
    assert loaded.access_token is None
    assert loaded.refresh_token is None
    assert loaded.expires_at is None


def test_export_secret_scrub_removes_marq_settings(engine: Engine, db_path: Path) -> None:
    secret_box = box()
    with session_factory(engine).begin() as session:
        MarqRepository(session, box=secret_box).save(
            MarqSettings(
                enabled=True,
                client_id="client-1",
                client_secret="secret-1",
                access_token="access-1",
                refresh_token="refresh-1",
            )
        )
    _scrub_secrets(db_path)
    with session_factory(engine)() as session:
        assert session.get(SettingOverride, MARQ_SETTINGS_KEY) is None
