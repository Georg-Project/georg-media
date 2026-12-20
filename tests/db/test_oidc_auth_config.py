# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for versioned OIDC sign-in schema, seeding, secrets, reload, and export."""

import sqlite3
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from georg.core.config import GeorgConfig, OidcAuthConfig
from georg.core.errors import ConfigError
from georg.core.secrets import (
    DB_SECRET_PLACEHOLDER,
    SECRETS_KEY_ENV,
    SecretBox,
    generate_key,
    oidc_auth_db_secret_ref,
    parse_db_secret_ref,
)
from georg.core.settings import OidcAuthSnapshot, assemble_config
from georg.db import create_engine, session_factory, upgrade
from georg.db.module_store import config_fingerprint, load_effective_config, make_secret_resolver
from georg.db.oidc_auth_store import (
    OidcAuthRepository,
    oidc_auth_snapshot,
    seed_oidc_auth_from_toml,
    warn_if_oidc_auth_toml_differs,
)
from georg.transfer import BUNDLE_DB, export_bundle, import_bundle
from georg.web.settings_view import mask, secret_values


def _db(tmp_path: Path, name: str = "georg.sqlite3") -> sessionmaker:  # type: ignore[type-arg]
    path = tmp_path / name
    upgrade(path)
    return session_factory(create_engine(path))


def _config(tmp_path: Path, auth: OidcAuthConfig | None = None) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path / "data",
        "inputs": [],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "outputs": [],
        "oidc_auth": auth,
    })  # fmt: skip


def _auth(
    client_secret: str | None = "env:OIDC_CLIENT_SECRET", **overrides: object
) -> OidcAuthConfig:
    values: dict[str, object] = {
        "enabled": True,
        "provider": "custom",
        "issuer_url": "https://idp.example",
        "client_id": "georg-media",
        "client_secret": client_secret,
    }
    values.update(overrides)
    return OidcAuthConfig.model_validate(values)


def test_oidc_auth_seed_rejects_enabled_incomplete_toml(tmp_path: Path) -> None:
    # An enabled TOML section missing issuer_url or client_id must fail the one-time
    # import atomically instead of seeding a version config assembly would reject forever.
    sessions = _db(tmp_path)
    broken = _config(
        tmp_path,
        OidcAuthConfig.model_validate({"enabled": True, "provider": "custom"}),
    )
    with (
        pytest.raises(ConfigError, match="missing issuer_url or client_id"),
        sessions.begin() as session,
    ):
        seed_oidc_auth_from_toml(broken, session)
    with sessions() as session:
        repo = OidcAuthRepository(session)
        assert repo.seeded_at() is None
        assert repo.versions() == []

    # Disabled partial configurations seed fine (stored-but-disabled UI state).
    partial = _config(
        tmp_path,
        OidcAuthConfig.model_validate({"enabled": False, "provider": "custom"}),
    )
    with sessions.begin() as session:
        assert seed_oidc_auth_from_toml(partial, session) is True
    with sessions() as session:
        current = OidcAuthRepository(session).current_version()
        assert current is not None and current.enabled is False

    # After seeding, the ignored TOML section can never block startup loading.
    with sessions() as session:
        snapshot = oidc_auth_snapshot(session)
    assert snapshot is not None
    assert assemble_config(broken, {}, [], oidc_auth=snapshot).oidc_auth is None


def test_oidc_auth_triggers_enforce_immutability(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    with sessions.begin() as session:
        repo = OidcAuthRepository(session)
        version = repo.save(
            enabled=True,
            provider="custom",
            issuer_url="https://idp.example",
            client_id="georg-media",
            client_secret_ref="env:OIDC_CLIENT_SECRET",
        )
        version_id = version.id

    with pytest.raises(IntegrityError, match="cannot be deleted"), sessions.begin() as session:
        session.execute(text("DELETE FROM oidc_auth_versions WHERE id = :id"), {"id": version_id})

    with pytest.raises(IntegrityError, match="immutable"), sessions.begin() as session:
        session.execute(
            text(
                "UPDATE oidc_auth_versions SET issuer_url = 'https://other.example' WHERE id = :id"
            ),
            {"id": version_id},
        )

    t1 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    t0 = t1 - timedelta(minutes=1)
    with sessions.begin() as session:
        assert OidcAuthRepository(session).stamp_worked(version_id, at=t1)
    with pytest.raises(IntegrityError, match="immutable"), sessions.begin() as session:
        session.execute(
            text("UPDATE oidc_auth_versions SET last_worked_at = :t WHERE id = :id"),
            {"t": t0.strftime("%Y-%m-%d %H:%M:%S.%f"), "id": version_id},
        )
    with sessions.begin() as session:
        assert OidcAuthRepository(session).stamp_worked(version_id, at=t1 + timedelta(minutes=1))


def test_oidc_auth_export_may_clear_ciphertext_but_not_replace_it(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    box = SecretBox.from_raw(generate_key())
    with sessions.begin() as session:
        repo = OidcAuthRepository(session)
        version = repo.save(
            enabled=True,
            provider="custom",
            issuer_url="https://idp.example",
            client_id="georg-media",
            client_secret_ref=None,
            secret="db-stored-secret",
            box=box,
        )
        version_id = version.id
    # Clearing ciphertext to NULL (the export scrub) is allowed.
    with sessions.begin() as session:
        session.execute(
            text("UPDATE oidc_auth_versions SET secrets_ciphertext = NULL WHERE id = :id"),
            {"id": version_id},
        )
    # Replacing it with another ciphertext is not.
    with pytest.raises(IntegrityError, match="immutable"), sessions.begin() as session:
        session.execute(
            text("UPDATE oidc_auth_versions SET secrets_ciphertext = :blob WHERE id = :id"),
            {"blob": b"replacement", "id": version_id},
        )


def test_oidc_auth_aad_is_domain_and_version_bound() -> None:
    box = SecretBox.from_raw(generate_key())
    oidc_ct = box.encrypt_oidc_auth({"client_secret": "secret"}, version_number=1)
    wp_ct = box.encrypt_wordpress_auth({"client_secret": "secret"}, version_number=1)
    module_ct = box.encrypt({"client_secret": "secret"}, module_config_id=1, version_number=1)
    assert oidc_ct is not None and wp_ct is not None and module_ct is not None
    assert box.decrypt_oidc_auth(oidc_ct, version_number=1) == {"client_secret": "secret"}
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt_oidc_auth(oidc_ct, version_number=2)
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt(oidc_ct, module_config_id=1, version_number=1)
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt_wordpress_auth(oidc_ct, version_number=1)
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt_oidc_auth(wp_ct, version_number=1)
    with pytest.raises(ConfigError, match="cannot decrypt"):
        box.decrypt_oidc_auth(module_ct, version_number=1)


def test_oidc_auth_toml_import_env_literal_absent_and_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # env: references are preserved verbatim.
    sessions = _db(tmp_path, "env.sqlite3")
    env_cfg = _config(tmp_path, _auth())
    with sessions.begin() as session:
        assert seed_oidc_auth_from_toml(env_cfg, session) is True
    with sessions() as session:
        repo = OidcAuthRepository(session)
        current = repo.current_version()
        assert current is not None
        assert current.client_secret_ref == "env:OIDC_CLIENT_SECRET"
        assert current.secrets_ciphertext is None
        assert repo.seeded_at() is not None
    with sessions.begin() as session:
        assert seed_oidc_auth_from_toml(env_cfg, session) is False

    # Literal secrets are encrypted when GEORG_SECRETS_KEY is available.
    literal = "oidc-plaintext-client-secret"
    key = generate_key()
    monkeypatch.setenv(SECRETS_KEY_ENV, key)
    sessions = _db(tmp_path, "literal.sqlite3")
    literal_cfg = _config(tmp_path, _auth(client_secret=literal))
    with sessions.begin() as session:
        assert seed_oidc_auth_from_toml(literal_cfg, session) is True
    with sessions() as session:
        repo = OidcAuthRepository(session)
        current = repo.current_version()
        assert current is not None
        assert current.client_secret_ref == DB_SECRET_PLACEHOLDER
        assert current.secrets_ciphertext is not None
        assert literal.encode() not in current.secrets_ciphertext
        assert repo.decrypt_secrets(current.id) == {"client_secret": literal}

    # Without a SecretBox, the legacy literal is kept with a warning that never leaks it.
    monkeypatch.delenv(SECRETS_KEY_ENV)
    sessions = _db(tmp_path, "plain.sqlite3")
    with caplog.at_level("WARNING"), sessions.begin() as session:
        assert seed_oidc_auth_from_toml(literal_cfg, session) is True
    assert any("field 'client_secret'" in rec.message for rec in caplog.records)
    assert all(literal not in rec.message for rec in caplog.records)
    with sessions() as session:
        current = OidcAuthRepository(session).current_version()
        assert current is not None and current.client_secret_ref == literal

    # Absent [oidc_auth] records seeding with no current version.
    sessions = _db(tmp_path, "absent.sqlite3")
    with sessions.begin() as session:
        assert seed_oidc_auth_from_toml(_config(tmp_path), session) is True
    with sessions() as session:
        repo = OidcAuthRepository(session)
        assert repo.seeded_at() is not None
        assert repo.row().current_version_id is None
        assert repo.versions() == []


def test_oidc_auth_startup_drift_warning_never_leaks_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_secret = "old-plaintext-secret"
    new_secret = "new-plaintext-secret"
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    sessions = _db(tmp_path)
    original = _config(tmp_path, _auth(client_secret=old_secret))
    with sessions.begin() as session:
        assert seed_oidc_auth_from_toml(original, session) is True

    changed = _config(tmp_path, _auth(client_secret=new_secret, issuer_url="https://other.example"))
    caplog.clear()
    with caplog.at_level("WARNING"), sessions() as session:
        warn_if_oidc_auth_toml_differs(changed, session)
    messages = [rec.message for rec in caplog.records]
    assert any("TOML [oidc_auth] differs" in message for message in messages)
    assert all(old_secret not in message and new_secret not in message for message in messages)


def test_oidc_auth_dbsecret_resolution_masking_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plaintext = "resolve-me-client-secret"
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    sessions = _db(tmp_path)
    cfg = _config(tmp_path, _auth(client_secret=plaintext))
    with sessions.begin() as session:
        assert seed_oidc_auth_from_toml(cfg, session) is True
        snapshot = oidc_auth_snapshot(session)
    assert snapshot is not None
    effective = assemble_config(cfg, {}, [], oidc_auth=snapshot)
    auth = effective.oidc_auth
    assert auth is not None
    assert auth.version_id is not None
    token = oidc_auth_db_secret_ref(auth.version_id)
    assert auth.client_secret == token
    assert parse_db_secret_ref(token) == (auth.version_id, "client_secret")
    resolver = make_secret_resolver(sessions)
    assert resolver(token) == plaintext

    dumped = effective.model_dump(mode="json")
    assert mask(dumped)["oidc_auth"]["client_secret"] == "stored in Georg"
    assert plaintext in secret_values(effective, resolver=resolver)
    assert plaintext not in str(mask(dumped))


def test_assemble_config_and_fingerprint_include_oidc_auth(tmp_path: Path) -> None:
    cfg = _config(tmp_path, _auth())
    snapshot = OidcAuthSnapshot(
        version_id=17,
        enabled=True,
        provider="georg",
        issuer_url="https://db.example",
        client_id="db-client",
        client_secret_ref=DB_SECRET_PLACEHOLDER,
        org_id="org-uuid",
    )
    assembled = assemble_config(cfg, {}, [], oidc_auth=snapshot)
    assert assembled.oidc_auth is not None
    assert assembled.oidc_auth.issuer_url == "https://db.example"
    assert assembled.oidc_auth.client_secret == "dbsecret:oidc_auth:17:client_secret"
    assert assembled.oidc_auth.version_id == 17
    assert assembled.oidc_auth.org_id == "org-uuid"

    disabled = assemble_config(cfg, {}, [], oidc_auth=OidcAuthSnapshot(version_id=None))
    assert disabled.oidc_auth is None

    # Public PKCE clients keep a null client_secret through assembly.
    public = assemble_config(
        cfg,
        {},
        [],
        oidc_auth=OidcAuthSnapshot(
            version_id=18,
            enabled=True,
            provider="custom",
            issuer_url="https://db.example",
            client_id="db-client",
            client_secret_ref=None,
        ),
    )
    assert public.oidc_auth is not None
    assert public.oidc_auth.client_secret is None

    # Enabled but incomplete database versions fail closed.
    with pytest.raises(ConfigError, match="incomplete"):
        assemble_config(
            cfg,
            {},
            [],
            oidc_auth=OidcAuthSnapshot(version_id=19, enabled=True, provider="custom"),
        )

    # Normal config loading seeds and applies OIDC database state, replacing TOML
    # after the one-time import.
    active_sessions = _db(tmp_path, "active.sqlite3")
    effective, _ = load_effective_config(cfg, active_sessions, seed=True)
    assert effective.oidc_auth is not None
    assert effective.oidc_auth.enabled is True
    assert effective.oidc_auth.client_secret == "env:OIDC_CLIENT_SECRET"
    assert effective.oidc_auth.version_id == 1
    with active_sessions() as session:
        assert OidcAuthRepository(session).seeded_at() is not None

    # An instance without [oidc_auth] anywhere stays unconfigured (no-op).
    plain_sessions = _db(tmp_path, "plain.sqlite3")
    plain_effective, _ = load_effective_config(_config(tmp_path), plain_sessions, seed=True)
    assert plain_effective.oidc_auth is None

    sessions = _db(tmp_path, "fp.sqlite3")
    seedless_cfg = _config(tmp_path)
    with sessions.begin() as session:
        assert seed_oidc_auth_from_toml(seedless_cfg, session) is True
    with sessions() as session:
        first_fp = config_fingerprint(session)
    with sessions.begin() as session:
        OidcAuthRepository(session).save(
            enabled=False,
            provider="custom",
            issuer_url="https://idp.example",
            client_id="georg-media",
            client_secret_ref="env:OIDC_CLIENT_SECRET",
        )
    with sessions() as session:
        assert config_fingerprint(session) != first_fp


def test_oidc_auth_save_restore_reencrypts_and_versions(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    box = SecretBox.from_raw(generate_key())
    with sessions.begin() as session:
        repo = OidcAuthRepository(session)
        v1 = repo.save(
            enabled=True,
            provider="custom",
            issuer_url="https://one.example",
            client_id="client-1",
            client_secret_ref=None,
            secret="first-secret",
            box=box,
        )
        v2 = repo.save(
            enabled=False,
            provider="custom",
            issuer_url="https://two.example",
            client_id="client-2",
            client_secret_ref=DB_SECRET_PLACEHOLDER,
            box=box,
        )
        assert v2.number == 2
        assert repo.decrypt_secrets(v2.id, box) == {"client_secret": "first-secret"}
        v3 = repo.restore(v1.id, box=box)
        assert v3.number == 3
        assert v3.restored_from_version_id == v1.id
        assert repo.decrypt_secrets(v3.id, box) == {"client_secret": "first-secret"}
        assert [v.number for v in repo.versions()] == [3, 2, 1]
        current = repo.current_version()
        assert current is not None
        assert current.id == v3.id


def test_oidc_auth_stamp_worked_targets_exact_version(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    with sessions.begin() as session:
        repo = OidcAuthRepository(session)
        v1 = repo.save(
            enabled=True,
            provider="custom",
            issuer_url="https://idp.example",
            client_id="c1",
            client_secret_ref=None,
        )
        v2 = repo.save(
            enabled=True,
            provider="custom",
            issuer_url="https://idp.example",
            client_id="c2",
            client_secret_ref=None,
        )
    with sessions.begin() as session:
        repo = OidcAuthRepository(session)
        assert repo.stamp_worked(v1.id) is True
    with sessions() as session:
        repo = OidcAuthRepository(session)
        assert repo.get_version(v1.id).last_worked_at is not None
        assert repo.get_version(v2.id).last_worked_at is None
    with sessions.begin() as session:
        assert OidcAuthRepository(session).stamp_worked(999_999) is False


def test_export_scrubs_oidc_auth_and_import_warns(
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

    issuer_url = f"https://idp.example{data_dir}"
    with sessions.begin() as session:
        repo = OidcAuthRepository(session)
        literal_v = repo.save(
            enabled=False,
            provider="custom",
            issuer_url=issuer_url,
            client_id="georg-media",
            client_secret_ref="literal-secret-to-scrub",
        )
        current_v = repo.save(
            enabled=True,
            provider="custom",
            issuer_url=issuer_url,
            client_id="georg-media",
            client_secret_ref=None,
            secret="db-stored-secret",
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
        # The data-dir path rewrite must not corrupt the exact issuer identifier.
        assert {row[0] for row in conn.execute("SELECT issuer_url FROM oidc_auth_versions")} == {
            issuer_url
        }
        rows = {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                "SELECT id, client_secret_ref, secrets_ciphertext FROM oidc_auth_versions"
            )
        }
        assert rows[literal_id] == (DB_SECRET_PLACEHOLDER, None)
        assert rows[current_id] == (DB_SECRET_PLACEHOLDER, None)
        assert "literal-secret-to-scrub" not in repr(rows)
        trigger_names = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        }
        assert "trg_oidc_auth_versions_immutable" in trigger_names
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE oidc_auth_versions SET client_id = 'changed' WHERE id = ?",
                (current_id,),
            )
    finally:
        conn.close()

    dst_dir = tmp_path / "dst-data"
    dst_cfg = cfg.model_copy(update={"data_dir": dst_dir})
    with caplog.at_level("WARNING"):
        import_bundle(dst_cfg, bundle)
    messages = [rec.message for rec in caplog.records]
    assert any("client secret was scrubbed" in message for message in messages)
    assert any("georg auth local-admin-link" in message for message in messages)
    assert any("georg auth disable-oidc" in message for message in messages)


def test_georg_provider_requires_pinned_org_id() -> None:
    import pydantic

    with pytest.raises(pydantic.ValidationError, match="requires org_id"):
        OidcAuthConfig.model_validate(
            {
                "enabled": True,
                "provider": "georg",
                "issuer_url": "https://id.georg.church",
                "client_id": "georg-media",
            }
        )


def test_disabled_georg_provider_may_save_org_id_later() -> None:
    config = OidcAuthConfig.model_validate(
        {
            "enabled": False,
            "provider": "georg",
            "issuer_url": "https://id.georg.church",
            "client_id": "georg-media",
        }
    )
    assert config.org_id is None
