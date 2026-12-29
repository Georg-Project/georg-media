# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for module_configs schema triggers, TOML import, secrets, reload, stamping, and export."""

import base64
import json
import sqlite3
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import paramiko
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from georg.cli import main as cli_main
from georg.core.config import (
    GeorgConfig,
    NamedModuleConfig,
    OutputConfig,
    ProcessorsConfig,
)
from georg.core.config import (
    ModuleConfig as CoreModuleConfig,
)
from georg.core.errors import ConfigError
from georg.core.secrets import DB_SECRET_PLACEHOLDER, SecretBox, generate_key
from georg.core.types import ExternalRef, PublicationRequest
from georg.db import create_engine, session_factory, upgrade
from georg.db.module_store import (
    config_fingerprint,
    create_module_with_secrets,
    load_effective_config,
    make_secret_resolver,
    output_config_version,
    restore_module_version,
    save_module_version,
    seed_modules_from_toml,
)
from georg.db.repositories import (
    IdentityRepository,
    ModuleConfigRepository,
    SermonRepository,
    ServiceRepository,
    SettingsRepository,
    UserRepository,
)
from georg.gdrive.auth import GoogleTokens
from georg.jobs.queue import JobQueue
from georg.modules.outputs.sftp import SftpOptions, paramiko_connector
from georg.pipeline.registry import build_output
from georg.pipeline.service import DISCOVER_STAMP_MIN_AGE, discover, publish_sermon
from georg.pipeline.worker import Worker
from georg.storage.local import LocalStore
from georg.transfer import BUNDLE_DB, export_bundle


def _db(tmp_path: Path) -> sessionmaker:  # type: ignore[type-arg]
    path = tmp_path / "georg.sqlite3"
    upgrade(path)
    return session_factory(create_engine(path))


def _base_config(tmp_path: Path) -> GeorgConfig:
    inbox = tmp_path / "inbox"
    inbox.mkdir(exist_ok=True)
    return GeorgConfig(
        instance="stpaul",
        data_dir=tmp_path / "data",
        inputs=(
            NamedModuleConfig(name="inbox", type="local_folder", options={"root": str(inbox)}),
        ),
        processors=ProcessorsConfig(
            classifier=CoreModuleConfig(type="ina_yamnet"),
            transcriber=CoreModuleConfig(type="faster_whisper"),
            metadata=CoreModuleConfig(type="rules"),
        ),
        outputs=(
            OutputConfig(
                name="website",
                type="wordpress",
                renditions=("sermon",),
                transcript=True,
                options={
                    "base_url": "https://church.example",
                    "key_id": "k1",
                    "key": "env:WP_KEY",
                    "status": "draft",
                },
            ),
        ),
    )


def test_sqlite_triggers_enforce_immutability_and_ownership(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    with sessions.begin() as session:
        repo = ModuleConfigRepository(session)
        m1, v1 = repo.create("input", "drive", "google_drive", options={"folder_id": "f1"})
        _m2, v2 = repo.create("output", "site", "wordpress", options={"base_url": "https://a.test"})
        m1_id, v1_id, v2_id = m1.id, v1.id, v2.id

    # Deleting a version row is forbidden.
    with pytest.raises(IntegrityError, match="cannot be deleted"), sessions.begin() as session:
        session.execute(text("DELETE FROM module_config_versions WHERE id = :id"), {"id": v1_id})

    # Mutating options_json is forbidden.
    with pytest.raises(IntegrityError, match="immutable"), sessions.begin() as session:
        session.execute(
            text("UPDATE module_config_versions SET options_json = '{}' WHERE id = :id"),
            {"id": v1_id},
        )

    # Advancing last_worked_at is allowed; moving it backwards is forbidden.
    t1 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    t0 = t1 - timedelta(minutes=5)
    with sessions.begin() as session:
        assert ModuleConfigRepository(session).stamp_worked(v1_id, at=t1)
    with pytest.raises(IntegrityError, match="immutable"), sessions.begin() as session:
        session.execute(
            text("UPDATE module_config_versions SET last_worked_at = :t WHERE id = :id"),
            {"t": t0.strftime("%Y-%m-%d %H:%M:%S.%f"), "id": v1_id},
        )

    # Pointing current_version_id to another module's version is forbidden.
    with (
        pytest.raises(IntegrityError, match="belongs to another module"),
        sessions.begin() as session,
    ):
        session.execute(
            text("UPDATE module_configs SET current_version_id = :v WHERE id = :id"),
            {"v": v2_id, "id": m1_id},
        )

    # Changing module kind/name/type is forbidden.
    with pytest.raises(IntegrityError, match="cannot be changed"), sessions.begin() as session:
        session.execute(
            text("UPDATE module_configs SET name = 'renamed' WHERE id = :id"),
            {"id": m1_id},
        )


def test_toml_import_folds_setting_overrides_and_runs_once(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    cfg = _base_config(tmp_path)

    with sessions.begin() as session:
        admin = UserRepository(session).add("admin", "hash", role="admin")
        SettingsRepository(session).set("outputs.website.options.status", "publish", admin.id)
        SettingsRepository(session).set("retention.days", 30, admin.id)

    with sessions.begin() as session:
        assert seed_modules_from_toml(cfg, session) is True

    with sessions() as session:
        assert IdentityRepository(session).modules_seeded_at() is not None
        # Migrated output override removed; non-module override preserved.
        assert SettingsRepository(session).values() == {"retention.days": 30}
        repo = ModuleConfigRepository(session)
        out = repo.by_name("output", "website")
        assert out is not None
        ver = repo.current_version(out.id)
        assert ver.source == "toml_import"
        assert ver.options["status"] == "publish"

    # Second run is a no-op.
    with sessions.begin() as session:
        assert seed_modules_from_toml(cfg, session) is False


def test_internal_service_share_state_is_not_config_or_reload_state(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    cfg = _base_config(tmp_path)
    with sessions.begin() as session:
        admin = UserRepository(session).add("admin", "hash", role="admin")
        before = config_fingerprint(session)
        SettingsRepository(session).set(
            "service_share:1", {"status": "ready", "url": "https://example.test/share/x"}, admin.id
        )
        after = config_fingerprint(session)

    assert after == before
    effective, _ = load_effective_config(cfg, sessions, seed=False)
    assert effective.retention.days == cfg.retention.days


def test_output_config_version_reconstructs_immutable_archive_location(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    with sessions.begin() as session:
        mod, v1 = create_module_with_secrets(
            session,
            kind="output",
            name="archive",
            module_type="static_archive",
            options={"bucket": "old-bucket", "prefix": "archive/", "base_url": "https://old.test"},
        )
        v2 = save_module_version(
            session,
            mod.id,
            options={"bucket": "new-bucket", "prefix": "moved/", "base_url": "https://new.test"},
        )

    with sessions() as session:
        pinned = output_config_version(session, "archive", v1.id)

    assert pinned.version_id == v1.id
    assert pinned.options["bucket"] == "old-bucket"
    assert pinned.options["prefix"] == "archive/"
    assert v2.options["bucket"] == "new-bucket"


def test_secrets_create_edit_preserve_restore_and_resolve(tmp_path: Path) -> None:
    sessions = _db(tmp_path)
    box = SecretBox.from_raw(generate_key())
    wp_key = base64.urlsafe_b64encode(b"0" * 32).decode("ascii").rstrip("=")

    with sessions.begin() as session:
        admin = UserRepository(session).add("admin", "hash", role="admin")
        admin_id = admin.id
        mod, v1 = create_module_with_secrets(
            session,
            kind="output",
            name="site",
            module_type="wordpress",
            options={"base_url": "https://church.example", "key_id": "k1", "status": "draft"},
            secrets={"key": wp_key},
            renditions=("sermon",),
            transcript=True,
            created_by=admin_id,
            box=box,
        )
        mod_id, v1_id = mod.id, v1.id
        assert v1.options["key"] == DB_SECRET_PLACEHOLDER
        assert v1.secrets_ciphertext is not None
        assert wp_key.encode() not in v1.secrets_ciphertext

    # Editing a non-secret option preserves the stored secret under the new version's AAD.
    with sessions.begin() as session:
        v2 = save_module_version(
            session,
            mod_id,
            options={"base_url": "https://church.example", "key_id": "k1", "status": "publish"},
            created_by=admin_id,
            box=box,
        )
        v2_id = v2.id
        assert v2.number == 2
        assert v2.options["key"] == DB_SECRET_PLACEHOLDER
        assert v2.secrets_ciphertext is not None

    # Restoring v1 creates v3 with v1's options and re-encrypted secret.
    with sessions.begin() as session:
        v3 = restore_module_version(session, mod_id, v1_id, created_by=admin_id, box=box)
        v3_id = v3.id
        assert v3.number == 3
        assert v3.source == "restore"
        assert v3.restored_from_version_id == v1_id
        assert v3.options["status"] == "draft"

    # Secret resolver decrypts v1, v2, v3 and constructs a real WordPressOutput.
    resolver = make_secret_resolver(sessions, box=box)
    assert resolver(f"dbsecret:{v1_id}:key") == wp_key
    assert resolver(f"dbsecret:{v2_id}:key") == wp_key
    assert resolver(f"dbsecret:{v3_id}:key") == wp_key

    with sessions.begin() as session:
        IdentityRepository(session).mark_modules_seeded()
    effective, _ = load_effective_config(_base_config(tmp_path), sessions, seed=False)
    assert len(effective.outputs) == 1
    assert effective.outputs[0].options["key"] == f"dbsecret:{v3_id}:key"
    built = build_output(effective.outputs[0], timezone="UTC", resolver=resolver)
    assert built.name == "site"


def test_in_memory_google_credentials_and_sftp_private_key() -> None:
    sa_json = json.dumps({"type": "service_account", "client_email": "x@y.iam.gserviceaccount.com"})
    tokens = GoogleTokens(
        None, ["https://www.googleapis.com/auth/drive.readonly"], credentials_json=sa_json
    )
    assert tokens.path is None
    assert tokens._read()["type"] == "service_account"

    import io

    rsa = paramiko.RSAKey.generate(2048)
    buf = io.StringIO()
    rsa.write_private_key(buf)
    opts = SftpOptions(
        host="sftp.example",
        username="church",
        private_key=buf.getvalue(),
        remote_path="/phone/{date}.mp3",
    )
    connector = paramiko_connector(opts)
    assert callable(connector)

    bad_opts = SftpOptions(
        host="sftp.example",
        username="church",
        private_key="not-a-pem-key",
        remote_path="/phone/{date}.mp3",
    )
    with pytest.raises(ConfigError, match="cannot parse SFTP private key"):
        paramiko_connector(bad_opts)


def test_worker_reloads_module_configs_without_restart(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path)
    db_path = tmp_path / "georg.sqlite3"
    upgrade(db_path)
    engine = create_engine(db_path)
    worker = Worker(cfg, engine, worker_id="w")
    assert [o.name for o in worker.config.outputs] == ["website"]

    # Disable the output in the DB; next refresh_settings picks it up.
    with worker.sessions.begin() as session:
        repo = ModuleConfigRepository(session)
        out = repo.by_name("output", "website")
        assert out is not None
        repo.set_enabled(out.id, False)

    worker.refresh_settings()
    assert worker.config.outputs == ()


def test_discover_and_publish_stamp_last_worked_at(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path)
    db_path = tmp_path / "georg.sqlite3"
    upgrade(db_path)
    engine = create_engine(db_path)
    sessions = session_factory(engine)
    effective, _ = load_effective_config(cfg, sessions)
    assert effective.inputs[0].version_id is not None
    input_vid = effective.inputs[0].version_id
    output_vid = effective.outputs[0].version_id
    assert output_vid is not None

    # Discovery stamps input version once, then throttles within 10 minutes.
    discover(effective, sessions, JobQueue(engine))
    with sessions() as session:
        first_stamp = ModuleConfigRepository(session).get_version(input_vid).last_worked_at
    assert first_stamp is not None

    with sessions.begin() as session:
        repo = ModuleConfigRepository(session)
        assert not repo.stamp_worked(
            input_vid,
            at=first_stamp + DISCOVER_STAMP_MIN_AGE - timedelta(seconds=1),
            min_age=DISCOVER_STAMP_MIN_AGE,
        )
        assert repo.stamp_worked(
            input_vid,
            at=first_stamp + DISCOVER_STAMP_MIN_AGE + timedelta(seconds=1),
            min_age=DISCOVER_STAMP_MIN_AGE,
        )

    # Publish stamps the exact output version immediately.
    class FakeOutput:
        name = "website"
        renditions = frozenset({"sermon"})
        wants_transcript = False

        def find_existing(self, key: str) -> ExternalRef | None:
            return None

        def publish(self, req: PublicationRequest) -> ExternalRef:
            return ExternalRef(
                target="website", external_id="42", url="https://church.example/sermons/42"
            )

    store = LocalStore.for_data_dir(effective.data_dir)
    mp3 = tmp_path / "s.mp3"
    mp3.write_bytes(b"fake-mp3")
    stored = store.put(mp3, mime="audio/mpeg")
    with sessions.begin() as session:
        from georg.core.types import SermonMetadata, ServiceBoundaries, SourceItem, SourcePart

        svc, _ = ServiceRepository(session).add_discovered(
            SourceItem(
                source_type="local_folder",
                source_ref="s1",
                service_date=datetime(2026, 6, 7, tzinfo=UTC).date(),
                parts=(SourcePart(ref="p1", name="a.mp3"),),
            )
        )
        from georg.db.repositories import ArtifactRepository

        bounds = ServiceBoundaries(
            service_start_ms=0, sermon_start_ms=1000, sermon_end_ms=2000, service_end_ms=3000
        )
        ArtifactRepository(session).add(
            svc.id,
            "rendition",
            stored,
            storage_key=stored.sha256,
            meta={"name": "sermon", "boundaries": [0, 1000, 2000, 3000]},
        )
        sermons = SermonRepository(session)
        sermon = sermons.create(svc.id)
        rev = sermons.add_revision(
            sermon.id,
            author="system",
            boundaries=bounds,
            metadata=SermonMetadata(title="Grace", service_date=svc.service_date),
        )
        admin = UserRepository(session).add("admin", "hash", role="admin")
        sermons.approve(rev.id, approved_by=admin.id)
        sermon_id = sermon.id

    publish_sermon(effective, sessions, sermon_id, outputs=[FakeOutput()])
    with sessions() as session:
        out_stamp = ModuleConfigRepository(session).get_version(output_vid).last_worked_at
    assert out_stamp is not None


def test_export_bundle_scrubs_secrets_ciphertext(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    db_path = cfg.data_dir / "georg.sqlite3"
    upgrade(db_path)
    engine = create_engine(db_path)
    sessions = session_factory(engine)
    box = SecretBox.from_raw(generate_key())

    with sessions.begin() as session:
        _, ver = create_module_with_secrets(
            session,
            kind="output",
            name="site",
            module_type="wordpress",
            options={"base_url": "https://church.example", "key_id": "k1"},
            secrets={"key": "secret-value"},
            box=box,
        )
        ver_id = ver.id
        # Also test a literal credential imported into options_json from TOML.
        _, lit_ver = ModuleConfigRepository(session).create(
            "output",
            "phone",
            "sftp",
            options={
                "host": "sftp.example",
                "username": "u",
                "password": "literal-password",
                "remote_path": "/a.mp3",
            },
            source="toml_import",
        )
        lit_ver_id = lit_ver.id

    bundle = tmp_path / "export.tar.gz"
    export_bundle(cfg, engine, db_path, bundle)

    # Live DB still has ciphertext; exported snapshot has NULL and scrubbed literal secrets.
    with sessions() as session:
        assert ModuleConfigRepository(session).get_version(ver_id).secrets_ciphertext is not None

    with tarfile.open(bundle, "r:*") as tar:
        extracted = tmp_path / "extracted.sqlite3"
        member = tar.extractfile(BUNDLE_DB)
        assert member is not None
        extracted.write_bytes(member.read())
    conn = sqlite3.connect(extracted)
    try:
        row = conn.execute(
            "SELECT secrets_ciphertext FROM module_config_versions WHERE id = ?", (ver_id,)
        ).fetchone()
        lit_row = conn.execute(
            "SELECT options_json FROM module_config_versions WHERE id = ?", (lit_ver_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row == (None,)
    assert lit_row is not None
    assert "literal-password" not in lit_row[0]


def test_cli_secrets_generate_key(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_main(["secrets", "generate-key"]) == 0
    out = capsys.readouterr().out.strip()
    box = SecretBox.from_raw(out)
    ct = box.encrypt({"a": "b"}, module_config_id=1, version_number=1)
    assert ct is not None
    assert box.decrypt(ct, module_config_id=1, version_number=1) == {"a": "b"}


def test_concurrent_seeding_same_db_file(tmp_path: Path) -> None:
    import threading

    cfg = _base_config(tmp_path)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    db_path = cfg.data_dir / "georg.sqlite3"
    upgrade(db_path)

    engine_a = create_engine(db_path)
    engine_b = create_engine(db_path)
    sessions_a = session_factory(engine_a, immediate=False)
    sessions_b = session_factory(engine_b, immediate=False)

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    results: list[tuple[list[str], list[str]]] = []

    def run(sessions: sessionmaker[Session]) -> None:
        try:
            barrier.wait(timeout=5)
            effective, _ = load_effective_config(cfg, sessions, seed=True)
            results.append(
                ([i.name for i in effective.inputs], [o.name for o in effective.outputs])
            )
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run, args=(sessions_a,))
    t2 = threading.Thread(target=run, args=(sessions_b,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors
    assert results == [(["inbox"], ["website"]), (["inbox"], ["website"])]
    engine_a.dispose()
    engine_b.dispose()


def test_toml_import_encrypts_literal_secrets_or_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from georg.core.errors import ConfigError
    from georg.core.secrets import DB_SECRET_PLACEHOLDER, SECRETS_KEY_ENV

    literal_secret = "super-secret-wp-key-12345"
    cfg = _base_config(tmp_path).model_copy(
        update={
            "outputs": (
                OutputConfig(
                    name="website",
                    type="wordpress",
                    renditions=("sermon",),
                    options={
                        "base_url": "https://church.example",
                        "key_id": "k1",
                        "key": literal_secret,
                    },
                ),
            )
        }
    )

    # With SecretBox: literal secret moves into secrets_ciphertext.
    db_enc = tmp_path / "enc.sqlite3"
    upgrade(db_enc)
    sessions_enc = session_factory(create_engine(db_enc))
    box = SecretBox.from_raw(generate_key())
    with sessions_enc.begin() as session:
        seed_modules_from_toml(cfg, session, box=box)
    with sessions_enc() as session:
        mod = ModuleConfigRepository(session).by_name("output", "website")
        assert mod is not None
        ver = ModuleConfigRepository(session).current_version(mod.id)
        assert ver.options["key"] == DB_SECRET_PLACEHOLDER
        assert ver.secrets_ciphertext is not None
        assert box.decrypt(ver.secrets_ciphertext, module_config_id=mod.id, version_number=1) == {
            "key": literal_secret
        }

    # Without SecretBox: kept in options_json with a warning naming the field, never the value.
    monkeypatch.delenv(SECRETS_KEY_ENV, raising=False)
    db_plain = tmp_path / "plain.sqlite3"
    upgrade(db_plain)
    sessions_plain = session_factory(create_engine(db_plain))
    with caplog.at_level("WARNING"), sessions_plain.begin() as session:
        seed_modules_from_toml(cfg, session)
    assert any("key" in rec.message and literal_secret not in rec.message for rec in caplog.records)

    # _split_secrets / create_module_with_secrets / save_module_version reject plaintext secrets.
    with sessions_enc.begin() as session, pytest.raises(ConfigError, match="secret field 'key'"):
        create_module_with_secrets(
            session,
            kind="output",
            name="site2",
            module_type="wordpress",
            options={"base_url": "https://church.example", "key_id": "k1", "key": literal_secret},
            box=box,
        )


def test_worker_refresh_settings_uses_single_query_when_unchanged(tmp_path: Path) -> None:
    from sqlalchemy import event

    from georg.pipeline.worker import Worker

    cfg = _base_config(tmp_path)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    db_path = cfg.data_dir / "georg.sqlite3"
    upgrade(db_path)
    engine = create_engine(db_path)

    worker = Worker(cfg, engine)
    statements: list[str] = []

    def count_sql(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count_sql)
    try:
        worker.refresh_settings()
    finally:
        event.remove(engine, "before_cursor_execute", count_sql)

    selects = [s for s in statements if s.strip().upper().startswith("SELECT")]
    assert len(selects) == 1
    assert not any("BEGIN IMMEDIATE" in s.upper() for s in statements)
    engine.dispose()
