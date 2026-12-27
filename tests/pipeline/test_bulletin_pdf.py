# SPDX-License-Identifier: AGPL-3.0-only
"""Offline end-to-end bulletin PDF cataloguing and archive publication tests."""

import dataclasses
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pdf_fixture import make_pdf, pdf_bytes
from sqlalchemy import Engine
from test_local_run import processors, tone

from georg.core.config import GeorgConfig, OutputConfig, RenditionSpec
from georg.core.secrets import SECRETS_KEY_ENV, generate_key
from georg.core.types import ExternalRef, MetadataContext, PublicationRequest, SermonMetadata
from georg.db.engine import session_factory
from georg.db.marq_store import MarqRepository, MarqSettings
from georg.db.repositories import ArtifactRepository, SermonRepository, UserRepository
from georg.jobs.queue import JobQueue
from georg.modules.outputs.static_archive import StaticArchiveOutput
from georg.modules.outputs.static_archive.storage import StoredObject
from georg.pipeline import discover, process_service, publish_sermon
from georg.pipeline import service as pipeline
from georg.storage.local import LocalStore

BULLETIN_PAGES = [["All Saints Sunday", "November 1, 2026", "Holy Gospel John 11:32-44"]]


def _config(tmp_path: Path, *, bulletin_name: str | None = "bulletin.pdf") -> GeorgConfig:
    folder = tmp_path / "drive" / "SPX 11.01.26"
    folder.mkdir(parents=True)
    tone(folder / "1.wav", 5, 440)
    tone(folder / "2.wav", 7, 660)
    if bulletin_name is not None:
        make_pdf(folder / bulletin_name, BULLETIN_PAGES)
    old = time.time() - 3600
    for path in folder.iterdir():
        os.utime(path, (old, old))
    return GeorgConfig.model_validate(
        {
            "instance": "test",
            "data_dir": tmp_path / "data",
            "inputs": [
                {
                    "name": "drive",
                    "type": "local_folder",
                    "options": {"root": tmp_path / "drive", "folder_pattern": "SPX *"},
                }
            ],
            "processors": {
                k: {"type": "unused"}
                for k in ("classifier", "detector", "transcriber", "formatter", "metadata")
            },
        }
    )


class TestMetadata:
    version = "test-metadata-1"

    def generate(self, ctx: MetadataContext) -> SermonMetadata:
        return ctx.defaults.model_copy(
            update={"title": "Sermon for All Saints", "occasion": "All Saints", "preacher": "Eric"}
        )


def _process(config: GeorgConfig, engine: Engine) -> tuple[int, int, int]:
    sessions = session_factory(engine)
    [service_id] = discover(config, sessions, JobQueue(engine))
    procs = dataclasses.replace(processors(), metadata=TestMetadata())
    revision_id = process_service(config, sessions, service_id, procs)
    assert revision_id is not None
    with sessions() as session:
        [sermon] = SermonRepository(session).for_service(service_id)
        return service_id, sermon.id, revision_id


def _approve(engine: Engine, revision_id: int) -> None:
    with session_factory(engine).begin() as session:
        user = UserRepository(session).add("reviewer", "x", "admin")
        SermonRepository(session).approve(revision_id, approved_by=user.id)


@dataclass
class MemoryStore:
    objects: dict[str, bytes] = field(default_factory=dict)
    content_types: dict[str, str] = field(default_factory=dict)

    def put(self, key: str, data: bytes, *, content_type: str, cache_control: str) -> None:
        self.objects[key] = data
        self.content_types[key] = content_type

    def get(self, key: str) -> bytes | None:
        return self.objects.get(key)

    def head(self, key: str) -> StoredObject | None:
        if key not in self.objects:
            return None
        data = self.objects[key]
        return StoredObject(key=key, size=len(data), sha256=hashlib.sha256(data).hexdigest())

    def list_keys(self, prefix: str, max_keys: int | None = None) -> list[str]:
        keys = sorted(key for key in self.objects if key.startswith(prefix))
        return keys[:max_keys] if max_keys is not None else keys

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)
        self.content_types.pop(key, None)


class RecordingOutput:
    name = "recording"
    renditions = frozenset({"bulletin_pdf"})
    wants_transcript = False

    def __init__(self) -> None:
        self.requests: list[PublicationRequest] = []

    def find_existing(self, publication_key: str) -> ExternalRef | None:
        return None

    def publish(self, request: PublicationRequest) -> ExternalRef:
        self.requests.append(request)
        return ExternalRef(target=self.name, external_id="recording-1")


def _archive(store: MemoryStore, *, include_bulletin_pdf: bool = True) -> StaticArchiveOutput:
    config = OutputConfig(
        name="archive",
        type="static_archive",
        options={
            "bucket": "sermons-bucket",
            "region": "us-east-2",
            "base_url": "https://sermons.example.org",
            "church_name": "Example Church",
            "archive_title": "Sermon Archive",
            "accent": "#354f8c",
            "include_bulletin_pdf": include_bulletin_pdf,
        },
        renditions=("sermon",),
        transcript=True,
    )
    return StaticArchiveOutput(config, store=store)


def _latest_bulletin_url(store: MemoryStore) -> str | None:
    latest = json.loads(store.objects["latest.json"])
    return latest["sermon"]["bulletin_url"]


def _sermon_html(store: MemoryStore) -> str:
    key = next(
        key for key in store.objects if key.startswith("sermons/") and key.endswith("index.html")
    )
    return store.objects[key].decode()


def test_companion_pdf_is_catalogued_as_bulletin_pdf(tmp_path: Path, engine: Engine) -> None:
    config = _config(tmp_path)
    service_id, _sermon_id, _revision_id = _process(config, engine)
    with session_factory(engine)() as session:
        [bulletin] = ArtifactRepository(session).for_service(service_id, "bulletin_pdf")
        assert bulletin.mime == "application/pdf"
        assert bulletin.meta == {"name": "bulletin.pdf", "source": "companion_document"}
        assert bulletin.sha256 == hashlib.sha256(pdf_bytes(BULLETIN_PAGES)).hexdigest()
        assert bulletin.size == len(pdf_bytes(BULLETIN_PAGES))


def test_reprocess_without_companion_removes_stale_bulletin(tmp_path: Path, engine: Engine) -> None:
    config = _config(tmp_path)
    service_id, _sermon_id, _revision_id = _process(config, engine)
    (tmp_path / "drive" / "SPX 11.01.26" / "bulletin.pdf").unlink()

    procs = dataclasses.replace(processors(), metadata=TestMetadata())
    sessions = session_factory(engine)
    assert process_service(config, sessions, service_id, procs, reprocess=True) is not None
    with sessions() as session:
        assert ArtifactRepository(session).for_service(service_id, "bulletin_pdf") == []


def test_missing_bulletin_file_does_not_block_publication(tmp_path: Path, engine: Engine) -> None:
    config = _config(tmp_path)
    service_id, sermon_id, revision_id = _process(config, engine)
    sessions = session_factory(engine)
    with sessions() as session:
        [bulletin] = ArtifactRepository(session).for_service(service_id, "bulletin_pdf")
        LocalStore.for_data_dir(config.data_dir).path(bulletin.sha256).unlink()

    _approve(engine, revision_id)
    store = MemoryStore()
    enabled = _archive(store, include_bulletin_pdf=True)
    assert publish_sermon(config, sessions, sermon_id, outputs=[enabled]) == {
        "archive": "published"
    }
    assert _latest_bulletin_url(store) is None


def test_bulletin_does_not_replace_same_named_audio_rendition(
    tmp_path: Path, engine: Engine
) -> None:
    config = _config(tmp_path)
    config = config.model_copy(
        update={
            "renditions": (
                *config.renditions,
                RenditionSpec(name="bulletin_pdf", span="sermon", channels=1, vbr_quality=2),
            )
        }
    )
    _service_id, sermon_id, revision_id = _process(config, engine)
    _approve(engine, revision_id)

    output = RecordingOutput()
    sessions = session_factory(engine)
    assert publish_sermon(config, sessions, sermon_id, outputs=[output]) == {
        "recording": "published"
    }
    assert output.requests[0].files["bulletin_pdf"].mime == "audio/mpeg"


def _configure_marq(engine: Engine, monkeypatch: pytest.MonkeyPatch, bulletin: bytes) -> None:
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    with session_factory(engine).begin() as session:
        MarqRepository(session).save(
            MarqSettings(
                enabled=True,
                client_id="client-1",
                client_secret="secret-1",
                access_token="access-1",
                refresh_token="refresh-1",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/projects":
            return httpx.Response(
                200,
                json={"projects": [{"id": "p1", "title": "November 1, 2026 Bulletin"}]},
            )
        if request.url.path == "/v1/projects/p1/exportJobs":
            return httpx.Response(200, json={"id": "job-1"})
        if request.url.path == "/v1/exportJobs/job-1":
            return httpx.Response(
                200,
                json={
                    "status": "complete",
                    "downloadUrl": "https://download.example.org/bulletin.pdf",
                },
            )
        if request.url.path == "/bulletin.pdf":
            return httpx.Response(200, content=bulletin)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    real_client = pipeline.MarqClient

    def client_with_transport(**kwargs: Any) -> pipeline.MarqClient:
        return real_client(
            **kwargs,
            transport=transport,
            poll_interval=0,
            sleep=lambda _seconds: None,
        )

    monkeypatch.setattr(pipeline, "MarqClient", client_with_transport)


def test_marq_bulletin_flows_end_to_end_into_static_archive(
    tmp_path: Path, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    bulletin = pdf_bytes(BULLETIN_PAGES)
    _configure_marq(engine, monkeypatch, bulletin)
    config = _config(tmp_path, bulletin_name=None)
    service_id, sermon_id, revision_id = _process(config, engine)
    sha256 = hashlib.sha256(bulletin).hexdigest()

    sessions = session_factory(engine)
    with sessions() as session:
        [artifact] = ArtifactRepository(session).for_service(service_id, "bulletin_pdf")
        assert artifact.mime == "application/pdf"
        assert artifact.sha256 == sha256
        assert artifact.meta == {"name": "marq-bulletin.pdf", "source": "marq"}

    _approve(engine, revision_id)
    store = MemoryStore()
    enabled = _archive(store, include_bulletin_pdf=True)
    assert publish_sermon(config, sessions, sermon_id, outputs=[enabled]) == {
        "archive": "published"
    }

    bulletin_key = f"assets/bulletins/{sha256}.pdf"
    assert store.objects[bulletin_key] == bulletin
    assert store.content_types[bulletin_key] == "application/pdf"
    assert "Download Bulletin (PDF)" in _sermon_html(store)
    assert _latest_bulletin_url(store) == (
        f"https://sermons.example.org/assets/bulletins/{sha256}.pdf"
    )

    # Toggling the archive option re-enters idempotent publication, hides the link while
    # preserving the bulletin state, and cleanly restores it when re-enabled.
    disabled = _archive(store, include_bulletin_pdf=False)
    assert publish_sermon(config, sessions, sermon_id, outputs=[disabled]) == {
        "archive": "published"
    }
    assert _latest_bulletin_url(store) is None
    assert "Download Bulletin (PDF)" not in _sermon_html(store)
    state_key = next(key for key in store.objects if key.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert state["bulletin_pdf"]["sha256"] == sha256

    reenabled = _archive(store, include_bulletin_pdf=True)
    assert publish_sermon(config, sessions, sermon_id, outputs=[reenabled]) == {
        "archive": "published"
    }
    assert "Download Bulletin (PDF)" in _sermon_html(store)
    assert _latest_bulletin_url(store) == (
        f"https://sermons.example.org/assets/bulletins/{sha256}.pdf"
    )
