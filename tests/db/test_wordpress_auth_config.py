# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for versioned WordPress sign-in schema, seeding, secrets, reload, and export."""

import sqlite3
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from georg.core.config import GeorgConfig, WordPressAuthConfig
from georg.core.errors import ConfigError
from georg.core.secrets import (
    DB_SECRET_PLACEHOLDER,
    SECRETS_KEY_ENV,
    SecretBox,
    generate_key,
    parse_db_secret_ref,
    wp_auth_db_secret_ref,
)
from georg.core.settings import WordPressAuthSnapshot, assemble_config
from georg.db import create_engine, session_factory, upgrade
from georg.db.module_store import config_fingerprint, load_effective_config, make_secret_resolver
from georg.db.wordpress_auth_store import (
    WordPressAuthRepository,
    seed_wordpress_auth_from_toml,
    warn_if_wordpress_auth_toml_differs,
    wordpress_auth_snapshot,
)
from georg.transfer import BUNDLE_DB, export_bundle, import_bundle
from georg.web.settings_view import mask, secret_values


def _db(tmp_path: Path, name: str = "georg.sqlite3") -> sessionmaker:  # type: ignore[type-arg]
    path = tmp_path / name
    upgrade(path)
    return session_factory(create_engine(path))


def _config(tmp_path: Path, auth: WordPressAuthConfig | None = None) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path / "data",
        "inputs": [],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "outputs": [],
        "wordpress_auth": auth,
    })  # fmt: skip


def _auth(key: str = "env:WP_AUTH_KEY", **overrides: object) -> WordPressAuthConfig:
    values: dict[str, object] = {
        "enabled": True,
        "site_url": "https://church.example",
        "key_id": "key-1",
        "key": key,
    }
    values.update(overrides)
    return WordPressAuthConfig.model_validate(values)


def test_wordpress_auth_triggers_enforce_immutability(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    with sessions.begin() as session:
        repo = WordPressAuthRepository(session)
        version = repo.save(
            enabled=True,
            site_url="https://church.example",
            key_id="key-1",
            key_ref="env:WP_AUTH_KEY",
        )
        version_id = version.id

    with pytest.raises(IntegrityError, match="cannot be deleted"), sessions.begin() as session:
        session.execute(
            text("DELETE FROM wordpress_auth_versions WHERE id = :id"), {"id": version_id}
        )

    with pytest.raises(IntegrityError, match="immutable"), sessions.begin() as session:
        session.execute(
            text(
                "UPDATE wordpress_auth_versions"
                " SET site_url = 'https://other.example' WHERE id = :id"
            ),
            {"id": version_id},
        )

    t1 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    t0 = t1 - timedelta(minutes=1)
    with sessions.begin() as session:
        assert WordPressAuthRepository(session).stamp_worked(version_id, at=t1)
    with pytest.raises(IntegrityError, match="immutable"), sessions.begin() as session:
        session.execute(
            text("UPDATE wordpress_auth_versions SET last_worked_at = :t WHERE id = :id"),
            {"t": t0.strftime("%Y-%m-%d %H:%M:%S.%f"), "id": version_id},
        )
    with sessions.begin() as session:
        assert WordPressAuthRepository(session).stamp_worked(
            version_id, at=t1 + timedelta(minutes=1)
        )


def test_wordpress_auth_aad_is_domain_and_version_bound() -> None:
    box = SecretBox.from_raw(generate_key())
    wp_ct = box.encrypt_wordpress_auth({"key": "secret"}, version_number=1)
    module_ct = box.encrypt({"key": "secret"}, module_config_id=1, version_number=1)
    assert wp_ct is not None and module_ct is not None
    assert box.decrypt_wordpress_auth(wp_ct, version_number=1) == {"key": "secret"}
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt_wordpress_auth(wp_ct, version_number=2)
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt(wp_ct, module_config_id=1, version_number=1)
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt_wordpress_auth(module_ct, version_number=1)


def test_wordpress_auth_toml_import_env_literal_absent_and_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # env: references are preserved verbatim.
    sessions = _db(tmp_path, "env.sqlite3")
    env_cfg = _config(tmp_path, _auth())
    with sessions.begin() as session:
        assert seed_wordpress_auth_from_toml(env_cfg, session) is True
    with sessions() as session:
        repo = WordPressAuthRepository(session)
        current = repo.current_version()
        assert current is not None
        assert current.key_ref == "env:WP_AUTH_KEY"
        assert current.secrets_ciphertext is None
        assert repo.seeded_at() is not None
    with sessions.begin() as session:
        assert seed_wordpress_auth_from_toml(env_cfg, session) is False

    # Literal keys are encrypted when GEORG_SECRETS_KEY is available.
    literal = "wp-auth-plaintext-key"
    key = generate_key()
    monkeypatch.setenv(SECRETS_KEY_ENV, key)
    sessions = _db(tmp_path, "literal.sqlite3")
    literal_cfg = _config(tmp_path, _auth(key=literal))
    with sessions.begin() as session:
        assert seed_wordpress_auth_from_toml(literal_cfg, session) is True
    with sessions() as session:
        repo = WordPressAuthRepository(session)
        current = repo.current_version()
        assert current is not None
        assert current.key_ref == DB_SECRET_PLACEHOLDER
        assert current.secrets_ciphertext is not None
        assert literal.encode() not in current.secrets_ciphertext
        assert repo.decrypt_secrets(current.id) == {"key": literal}

    # Without a SecretBox, the legacy literal is kept with a warning that never leaks it.
    monkeypatch.delenv(SECRETS_KEY_ENV)
    sessions = _db(tmp_path, "plain.sqlite3")
    with caplog.at_level("WARNING"), sessions.begin() as session:
        assert seed_wordpress_auth_from_toml(literal_cfg, session) is True
    assert any("field 'key'" in rec.message for rec in caplog.records)
    assert all(literal not in rec.message for rec in caplog.records)
    with sessions() as session:
        current = WordPressAuthRepository(session).current_version()
        assert current is not None and current.key_ref == literal

    # Absent [wordpress_auth] records seeding with no current version.
    sessions = _db(tmp_path, "absent.sqlite3")
    with sessions.begin() as session:
        assert seed_wordpress_auth_from_toml(_config(tmp_path), session) is True
    with sessions() as session:
        repo = WordPressAuthRepository(session)
        assert repo.seeded_at() is not None
        assert repo.row().current_version_id is None
        assert repo.versions() == []


def test_wordpress_auth_startup_drift_warning_never_leaks_keys(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_secret = "old-plaintext-key"
    new_secret = "new-plaintext-key"
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    sessions = _db(tmp_path)
    original = _config(tmp_path, _auth(key=old_secret))
    with sessions.begin() as session:
        assert seed_wordpress_auth_from_toml(original, session) is True

    changed = _config(tmp_path, _auth(key=new_secret, site_url="https://other.example"))
    caplog.clear()
    with caplog.at_level("WARNING"), sessions() as session:
        warn_if_wordpress_auth_toml_differs(changed, session)
    messages = [rec.message for rec in caplog.records]
    assert any("TOML [wordpress_auth] differs" in message for message in messages)
    assert all(old_secret not in message and new_secret not in message for message in messages)


def test_wordpress_auth_dbsecret_resolution_masking_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plaintext = "resolve-me-secret"
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    sessions = _db(tmp_path)
    cfg = _config(tmp_path, _auth(key=plaintext))
    with sessions.begin() as session:
        assert seed_wordpress_auth_from_toml(cfg, session) is True
        snapshot = wordpress_auth_snapshot(session)
    assert snapshot is not None
    effective = assemble_config(cfg, {}, [], snapshot)
    auth = effective.wordpress_auth
    assert auth is not None
    assert auth.version_id is not None
    token = wp_auth_db_secret_ref(auth.version_id)
    assert auth.key == token
    assert parse_db_secret_ref(token) == (auth.version_id, "key")
    resolver = make_secret_resolver(sessions)
    assert resolver(token) == plaintext

    dumped = effective.model_dump(mode="json")
    assert mask(dumped)["wordpress_auth"]["key"] == "stored in Georg"
    assert plaintext in secret_values(effective, resolver=resolver)
    assert plaintext not in str(mask(dumped))


def test_assemble_config_and_fingerprint_include_wordpress_auth(tmp_path: Path) -> None:
    cfg = _config(tmp_path, _auth())
    snapshot = WordPressAuthSnapshot(
        version_id=17,
        enabled=True,
        site_url="https://db.example",
        key_id="db-key",
        key_ref=DB_SECRET_PLACEHOLDER,
    )
    assembled = assemble_config(cfg, {}, [], snapshot)
    assert assembled.wordpress_auth is not None
    assert assembled.wordpress_auth.site_url == "https://db.example"
    assert assembled.wordpress_auth.key == "dbsecret:wp_auth:17:key"
    assert assembled.wordpress_auth.version_id == 17

    disabled = assemble_config(cfg, {}, [], WordPressAuthSnapshot(version_id=None))
    assert disabled.wordpress_auth is None

    # Until PR 2 activates the hook, normal config loading neither seeds nor applies
    # WordPress auth database state; TOML remains authoritative.
    inactive_sessions = _db(tmp_path, "inactive.sqlite3")
    effective, _ = load_effective_config(cfg, inactive_sessions, seed=True)
    assert effective.wordpress_auth is not None
    assert effective.wordpress_auth.enabled is True
    assert effective.wordpress_auth.key == "env:WP_AUTH_KEY"
    assert effective.wordpress_auth.version_id is None
    with inactive_sessions() as session:
        assert WordPressAuthRepository(session).seeded_at() is None

    sessions = _db(tmp_path)
    seedless_cfg = _config(tmp_path)
    with sessions.begin() as session:
        assert seed_wordpress_auth_from_toml(seedless_cfg, session) is True
    with sessions() as session:
        first_fp = config_fingerprint(session)
    with sessions.begin() as session:
        WordPressAuthRepository(session).save(
            enabled=False,
            site_url="https://church.example",
            key_id="key-1",
            key_ref="env:WP_AUTH_KEY",
        )
    with sessions() as session:
        assert config_fingerprint(session) != first_fp


def test_wordpress_auth_save_restore_reencrypts_and_versions(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    box = SecretBox.from_raw(generate_key())
    with sessions.begin() as session:
        repo = WordPressAuthRepository(session)
        v1 = repo.save(
            enabled=True,
            site_url="https://one.example",
            key_id="key-1",
            key_ref=None,
            secret="first-secret",
            box=box,
        )
        v2 = repo.save(
            enabled=False,
            site_url="https://two.example",
            key_id="key-2",
            key_ref=DB_SECRET_PLACEHOLDER,
            box=box,
        )
        assert v2.number == 2
        assert repo.decrypt_secrets(v2.id, box) == {"key": "first-secret"}
        v3 = repo.restore(v1.id, box=box)
        assert v3.number == 3
        assert v3.restored_from_version_id == v1.id
        assert repo.decrypt_secrets(v3.id, box) == {"key": "first-secret"}
        assert [v.number for v in repo.versions()] == [3, 2, 1]
        current = repo.current_version()
        assert current is not None
        assert current.id == v3.id


def test_export_scrubs_wordpress_auth_and_import_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    data_dir = tmp_path / "src-data"
    data_dir.mkdir()
    db_path = data_dir / "georg.sqlite3"
    upgrade(db_path)
    engine = create_engine(db_path)
    sessions = session_factory(engine)
    box = SecretBox.from_raw(generate_key())
    cfg = _config(tmp_path, _auth())
    cfg = cfg.model_copy(update={"data_dir": data_dir})

    site_url = f"https://church.example{data_dir}"
    with sessions.begin() as session:
        repo = WordPressAuthRepository(session)
        literal_v = repo.save(
            enabled=False,
            site_url=site_url,
            key_id="key-1",
            key_ref="literal-key-to-scrub",
        )
        current_v = repo.save(
            enabled=True,
            site_url=site_url,
            key_id="key-1",
            key_ref=None,
            secret="db-stored-key",
            box=box,
        )
        repo.mark_seeded()
        literal_id, current_id = literal_v.id, current_v.id

    bundle = tmp_path / "church.georg"
    export_bundle(cfg, engine, db_path, bundle)
    engine.dispose()

    with tarfile.open(bundle, "r:*") as tar:
        member = tar.extractfile(BUNDLE_DB)
        assert member is not None
        exported_db = tmp_path / "exported.sqlite3"
        exported_db.write_bytes(member.read())

    conn = sqlite3.connect(exported_db)
    try:
        rows = {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                "SELECT id, key_ref, secrets_ciphertext FROM wordpress_auth_versions"
            )
        }
        assert rows[literal_id] == (DB_SECRET_PLACEHOLDER, None)
        assert rows[current_id] == (DB_SECRET_PLACEHOLDER, None)
        assert {row[0] for row in conn.execute("SELECT site_url FROM wordpress_auth_versions")} == {
            site_url
        }
        assert "literal-key-to-scrub" not in repr(rows)
        trigger_names = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        }
        assert "trg_wordpress_auth_versions_immutable" in trigger_names
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE wordpress_auth_versions SET key_id = 'changed' WHERE id = ?",
                (current_id,),
            )
    finally:
        conn.close()

    dst_dir = tmp_path / "dst-data"
    dst_cfg = cfg.model_copy(update={"data_dir": dst_dir})
    with caplog.at_level("WARNING"):
        import_bundle(dst_cfg, bundle)
    messages = [rec.message for rec in caplog.records]
    assert any("database-stored signing key was scrubbed" in message for message in messages)
    assert any("georg auth local-admin-link" in message for message in messages)
    assert any("georg auth disable-wordpress" in message for message in messages)

    conn = sqlite3.connect(dst_dir / "georg.sqlite3")
    try:
        assert {row[0] for row in conn.execute("SELECT site_url FROM wordpress_auth_versions")} == {
            site_url
        }
    finally:
        conn.close()
