# SPDX-License-Identifier: AGPL-3.0-only
"""`georg export` / `georg import` / `georg resume` (fakes only, no network)."""

import json
import sqlite3
import tarfile
import types
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, select

from georg.core.config import GeorgConfig
from georg.core.errors import GeorgError, ModuleError
from georg.core.types import (
    ExternalRef,
    PublicationRequest,
    SermonMetadata,
    ServiceBoundaries,
    SourceItem,
    SourcePart,
)
from georg.db.engine import create_engine, database_path, session_factory
from georg.db.migrate import upgrade
from georg.db.models import Job, Publication
from georg.db.repositories import (
    ArtifactRepository,
    IdentityRepository,
    PublicationRepository,
    SermonRepository,
    ServiceRepository,
    SettingsRepository,
    UserRepository,
)
from georg.jobs.queue import JobQueue
from georg.pipeline.service import discover, publish_sermon
from georg.storage.local import LocalStore
from georg.transfer import export_bundle, import_bundle, resume


def make_config(data_dir: Path, input_root: Path) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": data_dir,
        "inputs": [{"name": "local", "type": "local_folder",
                    "options": {"root": input_root}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "outputs": [{"name": "website", "type": "wordpress"}],
        "review": {"require_approval": False},
    })  # fmt: skip


def make_service(engine: Engine, config: GeorgConfig, sermon_audio: Path) -> tuple[int, int]:
    """One service with a sermon, a revision, and a stored sermon-audio artifact."""
    item = SourceItem(
        source_type="local_folder",
        source_ref=str(config.data_dir / "recordings" / "SPX 11.01.26"),
        parts=(
            SourcePart(
                ref=str(config.data_dir / "recordings" / "SPX 11.01.26" / "1.wav"),
                name="1.wav",
            ),
        ),
        title="All Saints",
        service_date=date(2026, 11, 1),
        recorded_at=datetime(2026, 11, 1, 18, 0, tzinfo=UTC),
    )
    with session_factory(engine).begin() as s:
        service, _ = ServiceRepository(s).add_discovered(item)
        ref = LocalStore.for_data_dir(config.data_dir).put(sermon_audio, mime="audio/mpeg")
        artifact = ArtifactRepository(s).add(
            service.id, "sermon_audio", ref, storage_key=ref.sha256, meta={"name": "sermon"}
        )
        sermons = SermonRepository(s)
        sermon = sermons.create(service.id)
        revision = sermons.add_revision(
            sermon.id,
            author="system",
            boundaries=ServiceBoundaries(
                service_start_ms=0,
                sermon_start_ms=1000,
                sermon_end_ms=9000,
                service_end_ms=10000,
            ),
            metadata=SermonMetadata(title="All Saints", service_date=date(2026, 11, 1)),
            sermon_audio_artifact_id=artifact.id,
        )
        return sermon.id, revision.id


class FakeTarget:
    """An output that counts creates vs updates and answers find_existing."""

    def __init__(self, existing: ExternalRef | None = None, reachable: bool = True) -> None:
        self.name = "website"
        self.renditions = frozenset()
        self.wants_transcript = False
        self.creates = 0
        self.updates = 0
        self.existing = existing
        self.reachable = reachable
        self.requests: list[PublicationRequest] = []

    def find_existing(self, publication_key: str) -> ExternalRef | None:
        if not self.reachable:
            raise ConnectionError("target down")
        return self.existing

    def publish(self, request: PublicationRequest) -> ExternalRef:
        self.requests.append(request)
        if request.existing is not None:
            self.updates += 1
            return request.existing
        self.creates += 1
        return ExternalRef(target=self.name, external_id=f"post-{self.creates}")


@pytest.fixture
def exported(tmp_path: Path):
    """A source instance with one published sermon, exported to a bundle."""
    src_dir = tmp_path / "src" / "data"
    input_root = tmp_path / "src" / "recordings"
    input_root.mkdir(parents=True)
    audio = tmp_path / "sermon.mp3"
    audio.write_bytes(b"fake mp3 bytes")
    config = make_config(src_dir, input_root)
    db_path = database_path(src_dir)
    upgrade(db_path)
    engine = create_engine(db_path)
    sermon_id, _ = make_service(engine, config, audio)
    sessions = session_factory(engine)
    target = FakeTarget()
    statuses = publish_sermon(config, sessions, sermon_id, outputs=[target])
    assert statuses == {"website": "published"} and target.creates == 1
    with sessions.begin() as session:
        user = UserRepository(session).add("root", "not-a-password", "admin")
        SettingsRepository(session).set("retention.days", 45, user.id)
    bundle = tmp_path / "church.georg"
    report = export_bundle(config, engine, db_path, bundle)
    return types.SimpleNamespace(
        config=config,
        engine=engine,
        sessions=sessions,
        sermon_id=sermon_id,
        bundle=bundle,
        report=report,
        tmp_path=tmp_path,
    )


def test_export_freezes_source(exported) -> None:
    with exported.sessions() as s:
        assert IdentityRepository(s).state() == "frozen"
    with pytest.raises(ModuleError, match="frozen"):
        publish_sermon(exported.config, exported.sessions, exported.sermon_id, outputs=[])
    with pytest.raises(ModuleError, match="frozen"):
        discover(exported.config, exported.sessions, JobQueue(exported.engine))


def test_import_roundtrip(exported) -> None:
    dst = exported.tmp_path / "elsewhere" / "georg-data"
    new_config = make_config(dst, exported.tmp_path / "new" / "recordings")
    with exported.sessions() as s:
        church_id = IdentityRepository(s).church_id()

    report = import_bundle(new_config, exported.bundle)
    assert report.church_id == church_id
    assert report.artifacts_restored == 1

    engine = create_engine(database_path(dst))
    try:
        with session_factory(engine)() as s:
            identity = IdentityRepository(s)
            assert identity.church_id() == church_id
            assert identity.state() == "paused"
            # The data_dir path in the source ref was remapped to the new layout.
            [service] = ServiceRepository(s).newest_first()
            assert str(dst) in service.source_ref
            assert str(exported.config.data_dir) not in service.source_ref
            [pub] = s.scalars(select(Publication)).all()
            assert pub.status == "published" and pub.external_id == "post-1"
            assert not s.scalars(select(Job)).all()
            assert SettingsRepository(s).values()["retention.days"] == 45
        # The artifact landed in the new store.
        shas = [a.sha256 for a in ArtifactRepository(session_factory(engine)()).for_service(1)]
        assert all(LocalStore.for_data_dir(dst).exists(sha) for sha in shas)
    finally:
        engine.dispose()


def test_imported_publish_updates_existing_object(exported) -> None:
    dst = exported.tmp_path / "elsewhere" / "georg-data"
    new_config = make_config(dst, exported.tmp_path / "new" / "recordings")
    import_bundle(new_config, exported.bundle)
    engine = create_engine(database_path(dst))
    try:
        sessions = session_factory(engine)
        # Paused: publishing is refused before resume.
        with pytest.raises(ModuleError, match="paused"):
            publish_sermon(new_config, sessions, exported.sermon_id, outputs=[FakeTarget()])

        # Resume verifies the published object at its target.
        target = FakeTarget(existing=ExternalRef(target="website", external_id="post-1"))
        report = resume(new_config, sessions, targets={"website": target})
        assert report.resumed and report.problems == 0

        # A new revision approved later republishes as an update, not a create.
        with sessions.begin() as s:
            sermons = SermonRepository(s)
            current = sermons.current_revision(exported.sermon_id)
            sermons.add_revision(
                exported.sermon_id,
                author="user:1",
                boundaries=sermons.boundaries(current),
                metadata=sermons.metadata(current),
                transcript_markdown="edited",
            )
        statuses = publish_sermon(new_config, sessions, exported.sermon_id, outputs=[target])
        assert statuses == {"website": "published"}
        assert target.creates == 0 and target.updates == 1
        request = target.requests[0]
        assert request.existing is not None and request.existing.external_id == "post-1"
        with sessions() as s:
            [pub] = s.scalars(select(Publication)).all()
            assert pub.published_at is not None and pub.external_id == "post-1"
    finally:
        engine.dispose()


def test_resume_refuses_on_missing_publication(exported) -> None:
    dst = exported.tmp_path / "elsewhere" / "georg-data"
    new_config = make_config(dst, exported.tmp_path / "new" / "recordings")
    import_bundle(new_config, exported.bundle)
    engine = create_engine(database_path(dst))
    try:
        sessions = session_factory(engine)
        report = resume(new_config, sessions, targets={"website": FakeTarget()})
        assert not report.resumed and len(report.missing) == 1
        report = resume(new_config, sessions, force=True, targets={"website": FakeTarget()})
        assert report.resumed
    finally:
        engine.dispose()


def test_import_refuses_newer_georg(exported, tmp_path: Path) -> None:
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    db = bad_dir / "db.sqlite3"
    sqlite3.connect(db).close()
    manifest = {
        "format": 1,
        "alembic_revision": "9999",
        "files": {"db.sqlite3": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"},
    }
    (bad_dir / "manifest.json").write_text(json.dumps(manifest))
    bundle = tmp_path / "newer.georg"
    with tarfile.open(bundle, "w") as tar:
        tar.add(bad_dir / "manifest.json", arcname="manifest.json")
        tar.add(db, arcname="db.sqlite3")
    with pytest.raises(GeorgError, match="newer Georg"):
        import_bundle(make_config(tmp_path / "dst", tmp_path / "in"), bundle)


def test_import_refuses_existing_database(exported) -> None:
    with pytest.raises(GeorgError, match="already exists"):
        import_bundle(exported.config, exported.bundle)


def test_resume_requeues_work_dropped_on_import(exported) -> None:
    """Jobs are not exported; resume re-derives pending publishes and processing."""
    item = SourceItem(
        source_type="local_folder",
        source_ref=str(exported.config.data_dir / "recordings" / "new-service"),
        parts=(SourcePart(ref="x.wav", name="x.wav"),),
        title="Not yet processed",
        service_date=date(2026, 11, 8),
        recorded_at=datetime(2026, 11, 8, 18, 0, tzinfo=UTC),
    )
    with exported.sessions.begin() as s:
        service, _ = ServiceRepository(s).add_discovered(item)
        sermons = SermonRepository(s)
        revision = sermons.current_revision(exported.sermon_id)
        PublicationRepository(s).prepare(
            exported.sermon_id, "archive", revision.id, "georg:test:sermon-1:archive"
        )
        queue = JobQueue(exported.engine)
    queue.enqueue("publish", {"sermon_id": exported.sermon_id})

    bundle = exported.tmp_path / "reexported.georg"
    export_bundle(exported.config, exported.engine, database_path(exported.config.data_dir), bundle)
    dst = exported.tmp_path / "moved" / "georg-data"
    new_config = make_config(dst, exported.tmp_path / "new" / "recordings")
    import_bundle(new_config, bundle)

    engine = create_engine(database_path(dst))
    try:
        sessions = session_factory(engine)
        with sessions() as s:
            assert not s.scalars(select(Job)).all()
            assert SettingsRepository(s).values()["retention.days"] == 45
        new_queue = JobQueue(engine)
        target = FakeTarget(existing=ExternalRef(target="website", external_id="post-1"))
        report = resume(new_config, sessions, queue=new_queue, targets={"website": target})
        assert report.resumed
        with sessions() as s:
            jobs = {(j.kind, json.dumps(j.payload, sort_keys=True)) for j in s.scalars(select(Job))}
        assert ("publish", f'{{"sermon_id": {exported.sermon_id}}}') in jobs
        assert ("process", f'{{"service_id": {service.id}}}') in jobs
    finally:
        engine.dispose()


def test_frozen_instance_exports_again_but_never_resumes(exported) -> None:
    """A failed export leaves the source frozen; re-running is the recovery path."""
    report = export_bundle(
        exported.config,
        exported.engine,
        database_path(exported.config.data_dir),
        exported.tmp_path / "second.georg",
    )
    assert report.bundle.is_file()
    with pytest.raises(GeorgError, match="frozen"):
        resume(exported.config, exported.sessions)


def test_output_assets_roundtrip(tmp_path: Path) -> None:
    """`georg export` / `georg import` carry `<data_dir>/output-assets/` branding files."""
    from georg.core.assets import store_asset

    src_dir = tmp_path / "src" / "data"
    input_root = tmp_path / "src" / "recordings"
    input_root.mkdir(parents=True)
    config = make_config(src_dir, input_root)
    db_path = database_path(src_dir)
    upgrade(db_path)
    engine = create_engine(db_path)
    try:
        logo = b"\x89PNG\r\n\x1a\nnot-really-a-png-but-content-addressed"
        ref = store_asset(src_dir, logo, "png")
        digest = ref.split(":")[1]
        bundle = tmp_path / "church.georg"
        export_bundle(config, engine, db_path, bundle)
    finally:
        engine.dispose()

    dst = tmp_path / "dst" / "data"
    new_config = make_config(dst, tmp_path / "dst" / "recordings")
    import_bundle(new_config, bundle)
    restored = dst / "output-assets" / f"{digest}.png"
    assert restored.read_bytes() == logo

    # Corrupting the asset in the bundle is detected by its content-addressed name.
    bundle2 = tmp_path / "corrupt.georg"
    with tarfile.open(bundle) as src_tar, tarfile.open(bundle2, "w") as dst_tar:
        for member in src_tar.getmembers():
            data = src_tar.extractfile(member).read() if member.isfile() else b""
            if member.name.startswith("output-assets/"):
                data = b"tampered" + data
                manifest_size = len(data)
                member.size = manifest_size
            import io

            dst_tar.addfile(member, io.BytesIO(data) if member.isfile() else None)
    dst2 = tmp_path / "dst2" / "data"
    with pytest.raises(GeorgError, match=r"corrupt or missing|checksum"):
        import_bundle(make_config(dst2, tmp_path / "dst2" / "recordings"), bundle2)


def _moved_instance(exported, extra_outputs=(), seed_modules=False):
    """Export, import elsewhere, and return (new_config, engine) for the moved instance."""
    from georg.core.config import OutputConfig
    from georg.db.repositories import IdentityRepository, ModuleConfigRepository

    if seed_modules:
        with exported.sessions.begin() as s:
            repo = ModuleConfigRepository(s)
            repo.create("output", "archive", "static_archive", options={}, source="ui")
            repo.create(
                "output", "retired", "static_archive", options={}, source="ui", enabled=False
            )
            IdentityRepository(s).mark_modules_seeded()
    bundle = exported.tmp_path / f"reexported-{seed_modules}.georg"
    export_bundle(exported.config, exported.engine, database_path(exported.config.data_dir), bundle)
    dst = exported.tmp_path / f"moved-{seed_modules}" / "georg-data"
    new_config = make_config(dst, exported.tmp_path / "new" / "recordings")
    if extra_outputs:
        new_config = new_config.model_copy(
            update={
                "outputs": (
                    *new_config.outputs,
                    *(OutputConfig(name=n, type="static_archive") for n in extra_outputs),
                )
            }
        )
    import_bundle(new_config, bundle)
    return new_config, create_engine(database_path(dst))


def _resumed_rebuilds(new_config, engine):
    try:
        sessions = session_factory(engine)
        target = FakeTarget(existing=ExternalRef(target="website", external_id="post-1"))
        report = resume(new_config, sessions, queue=JobQueue(engine), targets={"website": target})
        assert report.resumed
        with sessions() as s:
            rebuilds = [j for j in s.scalars(select(Job)) if j.kind == "rebuild_output"]
        return sorted(j.payload["output"] for j in rebuilds)
    finally:
        engine.dispose()


def test_resume_requeues_archive_rebuilds_seeded(exported) -> None:
    """A seeded instance's database is the whole module list: enabled archives are
    rebuilt, disabled ones are not, and TOML additions no longer apply."""
    new_config, engine = _moved_instance(
        exported, extra_outputs=("toml_archive",), seed_modules=True
    )
    assert _resumed_rebuilds(new_config, engine) == ["archive"]


def test_resume_requeues_archive_rebuilds_unseeded(exported) -> None:
    """Before module seeding the TOML file rules, so its archives are rebuilt."""
    new_config, engine = _moved_instance(exported, extra_outputs=("toml_archive",))
    assert _resumed_rebuilds(new_config, engine) == ["toml_archive"]


def test_static_archive_provider_export_import_roundtrip(exported) -> None:
    """Provider presets and endpoint configuration survive instance export/import."""
    from georg.db.repositories import ModuleConfigRepository

    options = {
        "provider": "r2",
        "bucket": "sermons-r2",
        "region": "auto",
        "prefix": "georg/",
        "base_url": "https://sermons.example.org",
        "endpoint_url": "https://account123.r2.cloudflarestorage.com",
        "auth_mode": "access_key",
        "access_key_id": "env:R2_ACCESS_KEY_ID",
        "secret_access_key": "env:R2_SECRET_ACCESS_KEY",
        "church_name": "Example Church",
        "archive_title": "Sermons",
        "accent": "#354f8c",
    }
    with exported.sessions.begin() as s:
        ModuleConfigRepository(s).create(
            "output",
            "archive",
            "static_archive",
            options=options,
            renditions=("sermon",),
            transcript=True,
            source="ui",
        )
    bundle = exported.tmp_path / "provider-roundtrip.georg"
    export_bundle(exported.config, exported.engine, database_path(exported.config.data_dir), bundle)
    dst = exported.tmp_path / "provider-moved" / "georg-data"
    import_bundle(make_config(dst, exported.tmp_path / "new" / "recordings"), bundle)

    engine = create_engine(database_path(dst))
    try:
        with session_factory(engine)() as s:
            mod = ModuleConfigRepository(s).by_name("output", "archive")
            assert mod is not None
            version = ModuleConfigRepository(s).current_version(mod.id)
            assert version.options["provider"] == "r2"
            assert version.options["region"] == "auto"
            assert version.options["endpoint_url"] == options["endpoint_url"]
            assert version.options["prefix"] == "georg/"
    finally:
        engine.dispose()


def test_static_archive_feed_migration_export_import_roundtrip(exported) -> None:
    """feed_migration_mode and legacy_base_url survive instance export/import."""
    from georg.db.repositories import ModuleConfigRepository

    options = {
        "bucket": "sermons-r2",
        "base_url": "https://sermons.example.org",
        "church_name": "Example Church",
        "archive_title": "Sermons",
        "accent": "#354f8c",
        "feed_migration_mode": True,
        "legacy_base_url": "https://podcast-files.example.org",
    }
    with exported.sessions.begin() as s:
        ModuleConfigRepository(s).create(
            "output",
            "archive",
            "static_archive",
            options=options,
            renditions=("sermon",),
            transcript=True,
            source="ui",
        )
    bundle = exported.tmp_path / "feed-migration-roundtrip.georg"
    export_bundle(exported.config, exported.engine, database_path(exported.config.data_dir), bundle)
    dst = exported.tmp_path / "feed-migration-moved" / "georg-data"
    import_bundle(make_config(dst, exported.tmp_path / "new" / "recordings"), bundle)

    engine = create_engine(database_path(dst))
    try:
        with session_factory(engine)() as s:
            mod = ModuleConfigRepository(s).by_name("output", "archive")
            assert mod is not None
            version = ModuleConfigRepository(s).current_version(mod.id)
            assert version.options["feed_migration_mode"] is True
            assert version.options["legacy_base_url"] == "https://podcast-files.example.org"
    finally:
        engine.dispose()
