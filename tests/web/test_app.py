# SPDX-License-Identifier: AGPL-3.0-only
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from georg.core.config import GeorgConfig, OutputConfig
from georg.core.errors import ConfigError, ModuleError
from georg.core.types import (
    ExternalRef,
    SermonMetadata,
    ServiceBoundaries,
    SourceItem,
    SourcePart,
)
from georg.db.engine import session_factory
from georg.db.models import Service
from georg.db.models import SourcePart as SourcePartRow
from georg.db.repositories import (
    ActivityRepository,
    ArtifactRepository,
    PublicationRepository,
    SermonRepository,
    ServiceRepository,
    UserRepository,
)
from georg.db.types import utcnow
from georg.jobs.queue import JobQueue
from georg.modules.outputs.static_archive import StaticArchiveOutput
from georg.storage.local import LocalStore
from georg.web import create_app
from georg.web.app import (
    _church_year_start,
    _configured_zone,
    _first_sunday_in_advent,
    _is_in_current_church_year,
)
from georg.web.auth import hash_password

PASSWORD = "correct horse battery"
BOUNDS = ServiceBoundaries(
    service_start_ms=60_000,
    sermon_start_ms=1_200_500,
    sermon_end_ms=2_400_000,
    service_end_ms=3_600_000,
)
META = SermonMetadata(title="Saints", preacher="Eric", scripture=("Matthew 5:1-12",))
AUDIO = bytes(range(256)) * 40
PREVIEW_AUDIO = bytes(range(256)) * 4096
REPORT = {
    "proposal": {"confidence": 0.82, "explanation": "Sermon begins after the gospel reading."},
    "boundaries": {"service_start_ms": 60_000},
    "words_preserved": False,
    "discrepancies": ["dropped 'amen' near 0:31:02"],
}


@dataclass
class Env:
    client: TestClient
    queue: JobQueue
    engine: Engine
    sermon_id: int
    revision_id: int
    audio_id: int
    service_id: int


def _key(b: ServiceBoundaries) -> list[int]:
    return [b.service_start_ms, b.sermon_start_ms, b.sermon_end_ms, b.service_end_ms]


def _config(tmp_path: Path, review: dict[str, object] | None = None) -> GeorgConfig:
    review = dict(review or {})
    outputs = review.pop("outputs", ())
    timezone = review.pop("timezone", "UTC")
    return GeorgConfig.model_validate({
        "review": review,
        "outputs": outputs,
        "timezone": timezone,
        "instance": "test",
        "data_dir": tmp_path / "data",
        "inputs": [{"name": "drive", "type": "local_folder", "options": {"root": tmp_path}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
    })  # fmt: skip


@pytest.fixture
def env(engine: Engine, tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Env]:
    config = _config(tmp_path, getattr(request, "param", None))
    store = LocalStore.for_data_dir(config.data_dir)
    (tmp_path / "service_hq.mp3").write_bytes(AUDIO)
    (tmp_path / "report.json").write_text(json.dumps(REPORT))
    audio_ref = store.put(tmp_path / "service_hq.mp3", mime="audio/mpeg")
    report_ref = store.put(tmp_path / "report.json", mime="application/json")
    item = SourceItem(
        source_type="local_folder",
        source_ref="SPX 11.01.26",
        parts=(SourcePart(ref="1.wav", name="1.wav", size=1, checksum="x"),),
        title="SPX 11.01.26",
        service_date=date(2026, 11, 1),
    )
    with session_factory(engine).begin() as s:
        UserRepository(s).add("rev", hash_password(PASSWORD), "reviewer")
        UserRepository(s).add("root", hash_password(PASSWORD), "admin")
        UserRepository(s).add("look", hash_password(PASSWORD), "viewer")
        service, _ = ServiceRepository(s).add_discovered(item)
        artifacts = ArtifactRepository(s)
        audio = artifacts.add(
            service.id,
            "rendition",
            audio_ref,
            storage_key=audio_ref.sha256,
            meta={"name": "service_hq", "boundaries": _key(BOUNDS)},
        )
        artifacts.add(
            service.id,
            "boundary_proposal",
            report_ref,
            storage_key=report_ref.sha256,
            meta={"name": "report"},
        )
        sermons = SermonRepository(s)
        sermon = sermons.create(service.id)
        revision = sermons.add_revision(
            sermon.id,
            author="system",
            boundaries=BOUNDS,
            metadata=META,
            transcript_markdown="# Saints\n\nBlessed are the poor in spirit.",
            field_origins={"boundaries": "detector-1"},
        )
        ids = (sermon.id, revision.id, audio.id, service.id)
    queue = JobQueue(engine)
    app = create_app(config, engine, secret_key="test-secret", store=store, queue=queue)
    with TestClient(app) as client:
        yield Env(client, queue, engine, *ids)


def _csrf(client: TestClient, path: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text)
    assert match
    return match.group(1)


def _login(env: Env, username: str = "rev") -> None:
    token = _csrf(env.client, "/login")
    response = env.client.post(
        "/login",
        data={"username": username, "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303


def _form(env: Env, **changes: str) -> dict[str, str]:
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    form = dict(re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', html))
    for name in ("scripture", "summary", "transcript"):
        match = re.search(rf'<textarea[^>]*name="{name}"[^>]*>(.*?)</textarea>', html, re.S)
        if match:  # absent when hidden
            form[name] = match.group(1)
    form.pop("revision_id", None)
    form.pop("note", None)
    return {**form, **changes}


def _jobs(env: Env, kind: str) -> list[dict[str, object]]:
    return [j.payload for j in env.queue.list() if j.kind == kind]


def test_healthz_needs_no_login(env: Env) -> None:
    response = env.client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "idle_safe": False}


@pytest.mark.parametrize("path", ["/", "/activity", "/sermons/1", "/artifacts/1"])
def test_pages_require_login(env: Env, path: str) -> None:
    response = env.client.get(path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_wrong_password_is_rejected(env: Env) -> None:
    token = _csrf(env.client, "/login")
    response = env.client.post(
        "/login", data={"username": "rev", "password": "nope", "csrf_token": token}
    )
    assert response.status_code == 401
    assert env.client.get("/", follow_redirects=False).status_code == 303


def test_login_list_and_logout(env: Env) -> None:
    _login(env)
    page = env.client.get("/services")
    assert page.status_code == 200
    assert "SPX 11.01.26" in page.text
    assert "Needs review" in page.text
    token = _csrf(env.client, "/")
    assert env.client.post("/logout", data={"csrf_token": token}).status_code == 200
    assert env.client.get("/", follow_redirects=False).status_code == 303


def test_create_app_refuses_without_secret(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GEORG_SECRET_KEY", raising=False)
    with pytest.raises(ConfigError):
        create_app(_config(tmp_path), engine)


def test_post_without_csrf_token_is_rejected(env: Env) -> None:
    _login(env)
    form = _form(env, title="Hijacked")
    for bad in ("", "forged"):
        form["csrf_token"] = bad
        response = env.client.post(f"/sermons/{env.sermon_id}/revisions", data=form)
        assert response.status_code == 403
    assert env.client.post("/activity/discover").status_code == 403
    with session_factory(env.engine)() as s:
        assert len(SermonRepository(s).revisions(env.sermon_id)) == 1
    assert env.queue.list() == []


def test_additional_sermon_requires_csrf_login_and_editor(env: Env) -> None:
    assert env.client.post(f"/services/{env.service_id}/sermons").status_code == 403

    _login(env, "look")
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(f"/services/{env.service_id}/sermons", data={"csrf_token": token})
    assert response.status_code == 403
    with session_factory(env.engine)() as s:
        assert len(SermonRepository(s).for_service(env.service_id)) == 1


class ShareMemoryStore:
    """Minimal in-memory object store for private-share web tests."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.content_types: dict[str, str] = {}
        self.cache_control: dict[str, str] = {}
        self.content_dispositions: dict[str, str] = {}

    def put(self, key: str, data: bytes, *, content_type: str, cache_control: str) -> None:
        self.objects[key] = data
        self.content_types[key] = content_type
        self.cache_control[key] = cache_control

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        content_type: str,
        cache_control: str,
        content_disposition: str | None = None,
    ) -> None:
        self.put(key, path.read_bytes(), content_type=content_type, cache_control=cache_control)
        if content_disposition is not None:
            self.content_dispositions[key] = content_disposition

    def get(self, key: str) -> bytes | None:
        return self.objects.get(key)

    def head(self, key: str) -> Any:
        if key not in self.objects:
            return None
        from georg.modules.outputs.static_archive.storage import StoredObject

        return StoredObject(key=key, size=len(self.objects[key]))

    def list_keys(self, prefix: str, max_keys: int | None = None) -> list[str]:
        keys = sorted(key for key in self.objects if key.startswith(prefix))
        return keys[:max_keys] if max_keys is not None else keys

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)
        self.content_types.pop(key, None)
        self.cache_control.pop(key, None)
        self.content_dispositions.pop(key, None)


PRIVATE_ARCHIVE_REVIEW = {
    "outputs": [
        {
            "name": "archive",
            "type": "static_archive",
            "options": {
                "bucket": "sermons-bucket",
                "region": "us-east-2",
                "base_url": "https://sermons.example.org",
            },
        }
    ]
}


def _synthetic_service_video(path: Path) -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=duration=3:size=320x180:rate=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=3",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )


def _point_service_at_video(env: Env, video: Path) -> None:
    with session_factory(env.engine).begin() as session:
        part = session.scalars(
            select(SourcePartRow).where(SourcePartRow.service_id == env.service_id)
        ).one()
        part.ref = str(video)
        part.name = video.name
        part.size = video.stat().st_size
        part.mime = "video/mp4"
        service = ServiceRepository(session).get(env.service_id)
        service.hints = {**service.hints, "input": "drive"}
        sermons = SermonRepository(session)
        current = sermons.revision(env.revision_id)
        sermons.add_revision(
            env.sermon_id,
            author="user:1",
            boundaries=ServiceBoundaries(
                service_start_ms=0,
                sermon_start_ms=500,
                sermon_end_ms=2_000,
                service_end_ms=2_500,
            ),
            metadata=sermons.metadata(current),
            transcript_markdown=current.transcript_markdown,
            field_origins=current.field_origins,
            source_part_refs=[str(video)],
        )


@pytest.mark.parametrize("env", [PRIVATE_ARCHIVE_REVIEW], indirect=True)
def test_private_download_requires_csrf_login_and_editor(env: Env) -> None:
    path = f"/sermons/{env.sermon_id}/private-download"
    assert env.client.post(path).status_code == 403
    assert env.client.post(f"{path}/revoke").status_code == 403

    _login(env, "look")
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    for target in (path, f"{path}/revoke"):
        response = env.client.post(target, data={"csrf_token": token})
        assert response.status_code == 403

    _login(env)
    for target in (path, f"{path}/revoke"):
        assert env.client.post(target).status_code == 403
    assert _jobs(env, "private_service_share") == []


def test_private_download_section_hidden_without_static_archive(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Private service download link" not in html


@pytest.mark.parametrize("env", [PRIVATE_ARCHIVE_REVIEW], indirect=True)
def test_private_download_hidden_for_audio_only_recording(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Private service download link" not in html

    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/private-download",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 404
    assert _jobs(env, "private_service_share") == []


@pytest.mark.parametrize("env", [PRIVATE_ARCHIVE_REVIEW], indirect=True)
def test_private_download_uses_revision_video_parts_when_current_selection_changes(
    env: Env, tmp_path: Path
) -> None:
    video = tmp_path / "service.mp4"
    video.write_bytes(b"video")
    _point_service_at_video(env, video)
    with session_factory(env.engine).begin() as session:
        part = session.scalars(
            select(SourcePartRow).where(SourcePartRow.service_id == env.service_id)
        ).one()
        part.included = False

    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text

    assert "Private service download link" in html
    assert "Create private download link" in html


@pytest.mark.parametrize("env", [PRIVATE_ARCHIVE_REVIEW], indirect=True)
def test_private_service_download_end_to_end_and_revoke(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "service.mp4"
    _synthetic_service_video(video)
    _point_service_at_video(env, video)
    store = ShareMemoryStore()

    def build_archive(
        config: GeorgConfig, sessions: object, output_name: str, *args: object
    ) -> StaticArchiveOutput:
        assert output_name == "archive"
        output_config = OutputConfig(
            name="archive",
            type="static_archive",
            options={
                "bucket": "sermons-bucket",
                "region": "us-east-2",
                "base_url": "https://sermons.example.org",
                "church_name": "Example Church",
                "archive_title": "Sermon Archive",
                "accent": "#354f8c",
            },
        )
        return StaticArchiveOutput(output_config, store=store)

    monkeypatch.setattr("georg.pipeline.service_share._build_static_archive_output", build_archive)
    monkeypatch.setattr(
        "georg.pipeline.service_share.build_static_archive_output_version", build_archive
    )
    _login(env)
    page = env.client.get(f"/sermons/{env.sermon_id}")
    assert "Private service download link" in page.text
    assert "Create private download link" in page.text

    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/private-download",
        data={"csrf_token": token, "profile": "compact"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    jobs = env.queue.list()
    assert len(jobs) == 1
    assert jobs[0].kind == "private_service_share"
    pending = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Creating the private download link" in pending
    assert f'hx-get="/sermons/{env.sermon_id}/private-download-status"' in pending

    from georg.pipeline.service_share import run_private_service_share

    config = _config(tmp_path, PRIVATE_ARCHIVE_REVIEW)
    leased = env.queue.lease("test-worker")
    assert leased is not None
    url = run_private_service_share(config, session_factory(env.engine), dict(leased.payload))
    env.queue.complete(leased.id, "test-worker")
    match = re.fullmatch(
        r"https://sermons\.example\.org/share/([A-Za-z0-9_-]{43})/"
        r"2026-11-01-saints-service\.mp4",
        url,
    )
    assert match is not None
    key = url.removeprefix("https://sermons.example.org/")
    assert key in store.objects
    assert store.content_types[key] == "video/mp4"
    assert store.cache_control[key] == "private, no-store"
    assert store.content_dispositions[key] == 'attachment; filename="2026-11-01-saints-service.mp4"'
    assert len(store.objects[key]) > 0

    ready = env.client.get(f"/sermons/{env.sermon_id}").text
    assert url in ready
    assert "Copy link" in ready
    assert "Replace link" in ready
    assert "Revoke link" in ready
    assert "Compact 720p" in ready
    assert "unlisted" in ready.lower()
    assert 'hx-confirm="Create a replacement private download link?"' in ready
    assert 'hx-confirm="Revoke this private download link?"' in ready

    first_key = key
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/private-download",
        data={"csrf_token": token, "profile": "default"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    leased = env.queue.lease("test-worker")
    assert leased is not None
    original_revoke = StaticArchiveOutput.revoke_service_share
    failed_once = False

    def flaky_revoke(self: StaticArchiveOutput, relative_key: str) -> None:
        nonlocal failed_once
        if relative_key == first_key and not failed_once:
            failed_once = True
            raise RuntimeError("simulated object-store failure")
        original_revoke(self, relative_key)

    monkeypatch.setattr(StaticArchiveOutput, "revoke_service_share", flaky_revoke)
    with pytest.raises(ModuleError, match="could not delete the replaced private service share"):
        run_private_service_share(config, session_factory(env.engine), dict(leased.payload))
    assert first_key in store.objects
    assert [key for key in store.objects if key.startswith("share/")] == [first_key]

    replacement_url = run_private_service_share(
        config, session_factory(env.engine), dict(leased.payload)
    )
    env.queue.complete(leased.id, "test-worker")
    key = replacement_url.removeprefix("https://sermons.example.org/")
    assert key != first_key
    assert key in store.objects
    assert first_key not in store.objects

    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/private-download/revoke",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert key not in store.objects
    cleared = env.client.get(f"/sermons/{env.sermon_id}").text
    assert url not in cleared
    assert "Create private download link" in cleared


@pytest.mark.parametrize("env", [PRIVATE_ARCHIVE_REVIEW], indirect=True)
def test_private_share_ready_after_retention_can_copy_or_revoke_but_not_replace(env: Env) -> None:
    from georg.pipeline.service_share import save_service_share

    key = "share/retained-token/2026-11-01-saints-service.mp4"
    state = {
        "output_name": "archive",
        "output_version_id": None,
        "key": key,
        "url": f"https://sermons.example.org/{key}",
        "profile": "compact",
        "size_bytes": 10,
        "used_stream_copy": False,
        "created_at": "2026-11-01T12:00:00+00:00",
        "created_by": "rev",
        "status": "ready",
        "error": None,
    }
    sessions = session_factory(env.engine)
    with sessions.begin() as session:
        save_service_share(session, env.service_id, state, None)
        service = ServiceRepository(session).get(env.service_id)
        service.purged_at = utcnow()

    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text

    assert "Copy link" in html
    assert "Revoke link" in html
    assert "Replace link" not in html
    assert "removed by retention cleanup" in html


def test_private_share_revocation_rereads_finalized_replacement(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from georg.pipeline import service_share as share_mod

    sessions = session_factory(env.engine)
    first_key = "share/first-token/service.mp4"
    replacement_key = "share/replacement-token/service.mp4"
    first_state = {
        "output_name": "archive",
        "output_version_id": None,
        "key": first_key,
        "url": f"https://sermons.example.org/{first_key}",
        "profile": "compact",
        "size_bytes": 10,
        "used_stream_copy": False,
        "created_at": "2026-11-01T12:00:00+00:00",
        "created_by": "rev",
        "status": "ready",
        "error": None,
    }
    with sessions.begin() as session:
        share_mod.save_service_share(session, env.service_id, first_state, None)
    deleted: list[str] = []
    replaced = False

    class FakeOutput:
        def revoke_service_share(self, relative_key: str) -> None:
            deleted.append(relative_key)

    def build_with_concurrent_finalization(
        config: GeorgConfig, sessions_arg: object, output_name: str, output_version_id: object
    ) -> FakeOutput:
        nonlocal replaced
        if not replaced:
            replaced = True
            replacement = {
                **first_state,
                "key": replacement_key,
                "url": f"https://sermons.example.org/{replacement_key}",
            }
            with sessions.begin() as session:
                share_mod.save_service_share(session, env.service_id, replacement, None)
        return FakeOutput()

    monkeypatch.setattr(share_mod, "_build_share_output", build_with_concurrent_finalization)

    revoked = share_mod.revoke_private_service_share(_config(tmp_path), sessions, env.service_id)

    assert revoked == replacement_key
    assert deleted == [replacement_key]
    with sessions() as session:
        assert share_mod.load_service_share(session, env.service_id) is None


def test_add_additional_sermon_redirects_to_independent_blank_draft(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Add another sermon from this service" in html
    assert "Sermons in this service:" not in html

    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/services/{env.service_id}/sermons",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert re.fullmatch(r"/sermons/\d+", location)
    new_id = int(location.rsplit("/", 1)[1])
    assert new_id != env.sermon_id

    with session_factory(env.engine)() as s:
        repo = SermonRepository(s)
        first = repo.current_revision(env.sermon_id)
        second = repo.current_revision(new_id)
        assert first is not None and second is not None
        assert repo.metadata(first).title == "Saints"
        assert first.transcript_markdown is not None
        assert second.number == 1
        assert repo.boundaries(second) == BOUNDS
        assert second.source_part_refs == ["1.wav"]
        assert repo.metadata(second) == SermonMetadata()
        assert second.transcript_markdown is None

    first_page = env.client.get(f"/sermons/{env.sermon_id}").text
    second_page = env.client.get(location).text
    assert "Sermons in this service:" in first_page
    assert f'href="/sermons/{new_id}"' in first_page
    assert f'href="/sermons/{env.sermon_id}"' in second_page
    assert '<strong aria-current="page">Sermon 2</strong>' in second_page

    services_page = env.client.get("/services").text
    assert "Sermons:" in services_page
    assert f'href="/sermons/{env.sermon_id}"' in services_page
    assert f'href="/sermons/{new_id}"' in services_page


def test_login_post_requires_csrf(env: Env) -> None:
    response = env.client.post("/login", data={"username": "rev", "password": PASSWORD})
    assert response.status_code == 403


def test_review_page_shows_report_and_play_controls(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert 'value="0:20:00"' in html
    assert "82%" in html
    assert "after the gospel reading" in html
    assert "dropped &#39;amen&#39;" in html
    assert f'src="/artifacts/{env.audio_id}"' in html
    assert "Blessed are the poor" in html


def _add_preview(env: Env, tmp_path: Path) -> int:
    path = tmp_path / "preview.mp3"
    path.write_bytes(PREVIEW_AUDIO)
    ref = LocalStore.for_data_dir(tmp_path / "data").put(path, mime="audio/mpeg")
    with session_factory(env.engine).begin() as s:
        meta = {"name": "preview", "span": "recording"}
        artifact = ArtifactRepository(s).add(
            env.service_id, "rendition", ref, storage_key=ref.sha256, meta=meta
        )
        return artifact.id


def test_review_page_without_preview_falls_back_to_service_hq(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "has no whole-recording preview yet" in html
    assert "Reprocess the service" in html
    assert 'id="seek-audio" data-origin-ms="60000"' in html
    assert (
        '<output id="player-position" for="seek-audio" class="position">0:01:00.0</output>' in html
    )
    assert html.count('class="play-from"') == 4
    assert "set-from" not in html


def test_review_page_with_preview_uses_recording_time(env: Env, tmp_path: Path) -> None:
    preview_id = _add_preview(env, tmp_path)
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "no whole-recording preview" not in html
    main = f'src="/artifacts/{preview_id}" id="seek-audio" data-origin-ms="0"'
    assert main in html
    assert html.count('id="seek-audio"') == 1
    assert html.index(main) < html.index("Rendered audio (cut at the boundaries)")
    assert html.index("cut at the boundaries") < html.index(f'src="/artifacts/{env.audio_id}"')
    assert html.count(">preview<") == 0  # not listed again among the cut renditions
    assert (
        '<output id="player-position" for="seek-audio" class="position">0:00:00.0</output>' in html
    )
    for name in ("service_start", "sermon_start", "sermon_end", "service_end"):
        assert f'class="play-from" data-field="f-{name}"' in html


def _add_cut_preview(env: Env, tmp_path: Path, name: str, span: str) -> int:
    path = tmp_path / f"{name}.mp3"
    path.write_bytes(AUDIO + name.encode())
    ref = LocalStore.for_data_dir(tmp_path / "data").put(path, mime="audio/mpeg")
    with session_factory(env.engine).begin() as s:
        meta = {"name": name, "span": span, "preview": True, "boundaries": _key(BOUNDS)}
        return (
            ArtifactRepository(s)
            .add(env.service_id, "rendition", ref, storage_key=ref.sha256, meta=meta)
            .id
        )


def test_review_page_shows_cut_previews_and_downloads(env: Env, tmp_path: Path) -> None:
    _add_preview(env, tmp_path)
    service_id = _add_cut_preview(env, tmp_path, "service_preview", "service")
    sermon_id = _add_cut_preview(env, tmp_path, "sermon_preview", "sermon")
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    sermon_label = "Sermon (as cut, 0:20:00.5\N{EN DASH}0:40:00.0)"
    service_label = "Service (as cut, 0:01:00.0\N{EN DASH}1:00:00.0)"
    assert html.index(sermon_label) < html.index(service_label)
    for artifact_id in (sermon_id, service_id):
        assert f'<audio controls preload="metadata" src="/artifacts/{artifact_id}"' in html
    assert f'<a href="/artifacts/{env.audio_id}" download>service_hq</a>' in html
    assert f'src="/artifacts/{env.audio_id}"' not in html  # no full-quality player


def test_review_page_without_cut_previews_keeps_full_quality_players(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert f'src="/artifacts/{env.audio_id}"' in html
    assert "(as cut," not in html
    assert "Full quality:" not in html


@pytest.mark.parametrize("env", [{"hidden_fields": ["series", "summary"]}], indirect=True)
def test_hidden_fields_are_left_off_and_kept(env: Env) -> None:
    with session_factory(env.engine).begin() as s:
        sermons = SermonRepository(s)
        sermons.add_revision(
            env.sermon_id,
            author="system",
            boundaries=BOUNDS,
            metadata=META.model_copy(update={"series": "Beatitudes", "summary": "Blessed."}),
            transcript_markdown="# Saints",
        )
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert 'name="series"' not in html
    assert 'name="summary"' not in html
    assert 'name="occasion"' in html
    response = env.client.post(
        f"/sermons/{env.sermon_id}/revisions", data=_form(env, title="All Saints")
    )
    assert "Saved revision 3." in response.text
    with session_factory(env.engine)() as s:
        sermons = SermonRepository(s)
        revision = sermons.current_revision(env.sermon_id)
        assert revision is not None
        metadata = sermons.metadata(revision)
    assert (metadata.title, metadata.series, metadata.summary) == (
        "All Saints", "Beatitudes", "Blessed."
    )  # fmt: skip


def test_preview_supports_range_requests(env: Env, tmp_path: Path) -> None:
    preview_id = _add_preview(env, tmp_path)
    _login(env)
    part = env.client.get(f"/artifacts/{preview_id}", headers={"Range": "bytes=500000-500999"})
    assert part.status_code == 206
    assert part.content == PREVIEW_AUDIO[500_000:501_000]
    assert part.headers["content-range"] == f"bytes 500000-500999/{len(PREVIEW_AUDIO)}"
    assert part.headers["content-length"] == "1000"


def test_save_metadata_creates_revision_without_render(env: Env) -> None:
    _login(env)
    response = env.client.post(
        f"/sermons/{env.sermon_id}/revisions",
        data=_form(env, title="All Saints", transcript="# Saints\n\nBlessed are the meek."),
    )
    assert response.status_code == 200
    assert "Saved revision 2." in response.text
    with session_factory(env.engine)() as s:
        sermons = SermonRepository(s)
        revision = sermons.current_revision(env.sermon_id)
        assert revision is not None
        assert revision.number == 2
        assert revision.author.startswith("user:")
        assert sermons.metadata(revision).title == "All Saints"
        assert sermons.metadata(revision).preacher == "Eric"
        assert sermons.boundaries(revision) == BOUNDS
        assert revision.transcript_markdown == "# Saints\n\nBlessed are the meek."
        assert revision.field_origins == {
            "boundaries": "detector-1",
            "title": "user",
            "transcript": "user",
        }
    assert _jobs(env, "render") == []


def test_unchanged_form_saves_nothing(env: Env) -> None:
    _login(env)
    response = env.client.post(f"/sermons/{env.sermon_id}/revisions", data=_form(env))
    assert "No changes to save." in response.text
    with session_factory(env.engine)() as s:
        assert len(SermonRepository(s).revisions(env.sermon_id)) == 1
    assert env.queue.list() == []


def test_boundary_change_enqueues_render(env: Env) -> None:
    _login(env)
    response = env.client.post(
        f"/sermons/{env.sermon_id}/revisions", data=_form(env, sermon_end="0:41:30")
    )
    assert "being re-rendered" in response.text
    with session_factory(env.engine)() as s:
        sermons = SermonRepository(s)
        revision = sermons.current_revision(env.sermon_id)
        assert revision is not None
        assert sermons.boundaries(revision).sermon_end_ms == 2_490_000
        assert sermons.boundaries(revision).sermon_start_ms == 1_200_500
        assert revision.field_origins["boundaries"] == "user"
        assert revision.sermon_audio_artifact_id is None
        new_id = revision.id
    assert _jobs(env, "render") == [{"revision_id": new_id}]


def test_invalid_boundaries_are_not_saved(env: Env) -> None:
    _login(env)
    response = env.client.post(
        f"/sermons/{env.sermon_id}/revisions", data=_form(env, sermon_end="0:10:00")
    )
    assert response.status_code == 400
    assert "Times must be in order" in response.text
    assert env.queue.list() == []


def test_stale_form_is_not_saved(env: Env) -> None:
    _login(env)
    stale = _form(env, title="First")
    env.client.post(f"/sermons/{env.sermon_id}/revisions", data=_form(env, title="Second"))
    response = env.client.post(f"/sermons/{env.sermon_id}/revisions", data=stale)
    assert response.status_code == 400
    assert "was saved while you were editing" in response.text


def test_restore_creates_revision_and_renders_moved_boundaries(env: Env) -> None:
    _login(env)
    env.client.post(f"/sermons/{env.sermon_id}/revisions", data=_form(env, sermon_end="0:41:30"))
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/revisions/{env.revision_id}/restore",
        data={"csrf_token": token},
    )
    assert "Restored revision 1 as revision 3." in response.text
    with session_factory(env.engine)() as s:
        revision = SermonRepository(s).current_revision(env.sermon_id)
        assert revision is not None
        assert SermonRepository(s).boundaries(revision) == BOUNDS
        restored_id = revision.id
    assert _jobs(env, "render")[-1] == {"revision_id": restored_id}


def test_restore_across_different_recording_parts_is_refused(env: Env) -> None:
    with session_factory(env.engine).begin() as session:
        service = ServiceRepository(session).get(env.service_id)
        service.parts.append(
            SourcePartRow(
                position=1,
                ref="2.wav",
                name="2.wav",
                size=2,
                checksum="y",
                included=True,
            )
        )
        sermons = SermonRepository(session)
        current = sermons.current_revision(env.sermon_id)
        assert current is not None
        sermons.add_revision(
            env.sermon_id,
            author="user:1",
            boundaries=sermons.boundaries(current),
            metadata=sermons.metadata(current),
        )
        ServiceRepository(session).set_part_included(service.parts[0].id, False)
    _login(env)
    page = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Made from different recording parts" in page
    assert "Include the same parts and reprocess" in page

    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/revisions/{env.revision_id}/restore",
        data={"csrf_token": token},
    )
    assert "This revision was made from different recording parts (1.wav)" in response.text
    assert "Include the same parts and reprocess, or restore a newer revision." in response.text
    with session_factory(env.engine)() as session:
        assert len(SermonRepository(session).revisions(env.sermon_id)) == 2
    assert _jobs(env, "render") == []


def test_approve_enqueues_publish(env: Env) -> None:
    _login(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/approve",
        data={"csrf_token": token, "revision_id": str(env.revision_id), "note": "ok"},
    )
    assert "Approved revision 1." in response.text
    assert "queued" not in response.text
    assert 'hx-get="/sermons/1/publish-status" hx-trigger="every 3s"' in response.text
    with session_factory(env.engine)() as s:
        approval = SermonRepository(s).current_approval(env.sermon_id)
        assert approval is not None
        assert approval.revision_id == env.revision_id
    assert _jobs(env, "publish") == [
        {"sermon_id": env.sermon_id, "revision_id": env.revision_id, "approver": "rev"}
    ]
    assert f'data-status="{env.service_id}">Approved<' in env.client.get("/services").text


def _publication(env: Env, target: str, *, error: str | None = None) -> None:
    with session_factory(env.engine).begin() as s:
        pubs = PublicationRepository(s)
        pub = pubs.prepare(env.sermon_id, target, env.revision_id, f"key-{target}")
        pubs.mark_publishing(pub.id)
        if error:
            pubs.mark_failed(pub.id, error)
        else:
            pubs.mark_published(pub.id, ExternalRef(target=target, external_id="1"))


def _approve(env: Env) -> None:
    with session_factory(env.engine).begin() as s:
        SermonRepository(s).approve(env.revision_id, approved_by=1)


def test_publish_status_shows_publishing_while_the_job_is_active(env: Env) -> None:
    _login(env)
    _approve(env)
    _publication(env, "website")
    _publication(env, "podcast", error="HTTP 500")
    job_id = env.queue.enqueue("publish", {"sermon_id": env.sermon_id})
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert 'hx-trigger="every 3s"' in html
    # website already holds this revision, so the job leaves it alone.
    assert 'data-output="website">Published<' in html
    assert 'data-output="podcast">Publishing…<' in html

    leased = env.queue.lease("w")
    assert leased is not None and leased.id == job_id
    fragment = env.client.get(f"/sermons/{env.sermon_id}/publish-status").text
    assert 'data-output="podcast">Publishing…<' in fragment

    env.queue.complete(job_id, "w")
    fragment = env.client.get(f"/sermons/{env.sermon_id}/publish-status").text
    assert fragment.startswith('<div id="publish-status"')
    assert "hx-trigger" not in fragment
    assert 'data-output="website">Published<' in fragment
    assert 'data-output="podcast">Failed: HTTP 500<' in fragment
    assert "Publish again" in fragment


def test_publish_again_does_not_flash_a_contradicting_message(env: Env) -> None:
    _login(env)
    _approve(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(f"/sermons/{env.sermon_id}/publish", data={"csrf_token": token})
    assert "queued" not in response.text
    assert "Publishing…" in response.text
    assert _jobs(env, "publish") == [
        {"sermon_id": env.sermon_id, "revision_id": env.revision_id, "approver": "rev"}
    ]


OUTPUTS = {"outputs": [{"name": "website", "type": "unused"}, {"name": "phone", "type": "unused"}]}


def _status(env: Env) -> str:
    match = re.search(rf'data-status="{env.service_id}">([^<]*)<', env.client.get("/services").text)
    assert match is not None
    return match.group(1)


@pytest.mark.parametrize("env", [OUTPUTS], indirect=True)
def test_services_list_status_follows_review_and_publication(env: Env) -> None:
    _login(env)
    html = env.client.get("/services").text
    assert '<th scope="col">Sermon</th>' not in html
    assert "awaiting review" not in html
    assert _status(env) == "Needs review"

    _approve(env)
    assert _status(env) == "Approved"
    job_id = env.queue.enqueue("publish", {"sermon_id": env.sermon_id})
    assert _status(env) == "Publishing"
    assert env.queue.lease("w") is not None
    env.queue.complete(job_id, "w")

    _publication(env, "website")
    with session_factory(env.engine).begin() as s:
        PublicationRepository(s).prepare(env.sermon_id, "phone", env.revision_id, "key-phone")
    assert _status(env) == "Publishing"
    _publication(env, "phone", error="SFTP refused")
    assert _status(env) == "Publish failed (phone)"
    _publication(env, "phone")
    assert _status(env) == "Published"
    review = env.client.get(f"/sermons/{env.sermon_id}").text
    assert '<span class="badge">Published</span>' in review

    env.client.post(f"/sermons/{env.sermon_id}/revisions", data=_form(env, title="Newer"))
    assert _status(env) == "Edited since approval"


@pytest.mark.parametrize("env", [OUTPUTS], indirect=True)
def test_services_list_status_counts_partial_publication(env: Env) -> None:
    _login(env)
    _approve(env)
    assert _status(env) == "Approved"

    _publication(env, "website")
    assert _status(env) == "Published (1/2)"

    _publication(env, "phone")
    assert _status(env) == "Published"


@pytest.mark.parametrize("env", [OUTPUTS], indirect=True)
def test_services_list_partial_publication_yields_to_publishing(env: Env) -> None:
    _login(env)
    _approve(env)
    _publication(env, "website")
    with session_factory(env.engine).begin() as s:
        PublicationRepository(s).prepare(env.sermon_id, "phone", env.revision_id, "key-phone")
    assert _status(env) == "Publishing"


@pytest.mark.parametrize("env", [OUTPUTS], indirect=True)
def test_services_list_partial_publication_yields_to_failure(env: Env) -> None:
    _login(env)
    _approve(env)
    _publication(env, "website")
    _publication(env, "phone", error="SFTP refused")
    assert _status(env) == "Publish failed (phone)"


def test_service_without_a_revision_keeps_its_processing_status(env: Env) -> None:
    item = SourceItem(
        source_type="local_folder",
        source_ref="SPX 11.15.26",
        parts=(SourcePart(ref="2.wav", name="2.wav", size=1, checksum="y"),),
        title="SPX 11.15.26",
        service_date=date(2026, 11, 15),
    )
    with session_factory(env.engine).begin() as s:
        service, _ = ServiceRepository(s).add_discovered(item)
        service.status_summary = "transcribing"
        service_id = service.id
    _login(env)
    assert f'data-status="{service_id}">transcribing<' in env.client.get("/services").text
    assert "Status: transcribing." in env.client.get(f"/services/{service_id}").text


def test_approving_a_stale_revision_is_refused(env: Env) -> None:
    _login(env)
    env.client.post(f"/sermons/{env.sermon_id}/revisions", data=_form(env, title="Newer"))
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/approve",
        data={"csrf_token": token, "revision_id": str(env.revision_id)},
    )
    assert "A newer revision exists" in response.text
    assert _jobs(env, "publish") == []


def test_recording_parts_are_visible_to_viewers_but_read_only(env: Env) -> None:
    _login(env, username="look")
    page = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Recording parts" in page
    assert "1.wav" in page
    assert "Included" in page
    assert "included_part_ids" not in page
    assert "Reprocess with selected parts" not in page


@pytest.mark.parametrize("env", [{"timezone": "America/Chicago"}], indirect=True)
def test_recording_part_modified_time_uses_configured_timezone(env: Env) -> None:
    with session_factory(env.engine).begin() as session:
        part = ServiceRepository(session).get(env.service_id).parts[0]
        part.modified_at = datetime(2026, 7, 19, 13, 43, tzinfo=UTC)
    _login(env, username="look")
    page = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "File modified" in page
    assert "Jul 19, 2026 8:43 AM" in page


def test_reprocess_button_is_admin_only(env: Env) -> None:
    _login(env)
    assert "recording-parts-form" not in env.client.get(f"/sermons/{env.sermon_id}").text
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(f"/sermons/{env.sermon_id}/reprocess", data={"csrf_token": token})
    assert response.status_code == 403
    assert _jobs(env, "process") == []

    _login(env, username="root")
    assert "Reprocess with selected parts" in env.client.get(f"/sermons/{env.sermon_id}").text
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(f"/sermons/{env.sermon_id}/reprocess", data={"csrf_token": token})
    assert "Reprocessing queued" in response.text
    assert _jobs(env, "process") == [{"service_id": env.service_id, "reprocess": True}]


@pytest.mark.parametrize("running", [False, True])
def test_active_reprocess_disables_controls_and_shows_polling_status(
    env: Env, running: bool
) -> None:
    env.queue.enqueue("process", {"service_id": env.service_id, "reprocess": True})
    if running:
        assert env.queue.lease("worker") is not None
    _login(env, username="root")
    page = env.client.get(f"/sermons/{env.sermon_id}").text

    assert "Reprocessing… The whole pipeline is running again" in page
    assert f'hx-get="/sermons/{env.sermon_id}/reprocess-status"' in page
    assert re.search(r'name="included_part_ids"[^>]* disabled', page)
    assert len(re.findall(r"<button type=\"submit\" disabled>Reprocessing…</button>", page)) == 2


def test_duplicate_reprocess_does_not_enqueue_a_second_job(env: Env) -> None:
    env.queue.enqueue("process", {"service_id": env.service_id, "reprocess": True})
    with session_factory(env.engine).begin() as session:
        ServiceRepository(session).get(env.service_id).parts[0].included = False
    _login(env, username="root")
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    with session_factory(env.engine)() as session:
        part_id = ServiceRepository(session).get(env.service_id).parts[0].id

    response = env.client.post(
        f"/sermons/{env.sermon_id}/reprocess",
        data={
            "csrf_token": token,
            "manage_parts": "true",
            "included_part_ids": str(part_id),
        },
    )

    assert "Reprocessing is already queued or running for this service." in response.text
    assert len(_jobs(env, "process")) == 1
    with session_factory(env.engine)() as session:
        assert ServiceRepository(session).get(env.service_id).parts[0].included is False


def test_reprocess_status_reloads_and_controls_reenable_when_complete(env: Env) -> None:
    env.queue.enqueue("process", {"service_id": env.service_id, "reprocess": True})
    leased = env.queue.lease("worker")
    assert leased is not None
    env.queue.complete(leased.id, "worker")
    _login(env, username="root")

    status = env.client.get(f"/sermons/{env.sermon_id}/reprocess-status")
    assert "hx-redirect" not in status.headers
    assert "data-reprocess-finished" in status.text
    assert "hx-get=" not in status.text
    assert f'href="/sermons/{env.sermon_id}"' in status.text
    script = env.client.get("/static/review.js").text
    assert "data-reprocess-finished" in script
    assert "window.location.reload()" in script
    page = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Reprocess with selected parts" in page
    assert "Reprocess this service" in page
    assert "Reprocessing… The whole pipeline is running again" not in page


def test_reprocess_status_surfaces_failure_and_controls_reenable(env: Env) -> None:
    env.queue.enqueue("process", {"service_id": env.service_id, "reprocess": True})
    leased = env.queue.lease("worker")
    assert leased is not None
    env.queue.fail(leased.id, "worker", "detector exploded", retryable=False)
    _login(env, username="root")

    status = env.client.get(f"/sermons/{env.sermon_id}/reprocess-status")
    assert "hx-redirect" not in status.headers
    assert "Reprocessing failed: detector exploded" in status.text
    page = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Reprocessing failed: detector exploded" in page
    assert "Reprocess with selected parts" in page
    assert "Reprocess this service" in page


@pytest.mark.parametrize("scenario", ["clean", "dirty", "rejected-post"])
def test_reprocess_completion_reload_preserves_unsaved_edits_in_a_browser(
    env: Env, scenario: str
) -> None:
    """Drives the conditional reload in review.js (see the browser tests below)."""
    sync_api = pytest.importorskip("playwright.sync_api")
    env.queue.enqueue("process", {"service_id": env.service_id, "reprocess": True})
    leased = env.queue.lease("worker")
    assert leased is not None
    _login(env)
    base = "http://testserver"

    def serve(route: Any) -> None:
        url = urlsplit(route.request.url)
        target = url.path + (f"?{url.query}" if url.query else "")
        if route.request.method == "POST":
            response = env.client.post(
                target,
                content=route.request.post_data or "",
                headers={"Content-Type": route.request.headers.get("content-type", "")},
            )
        else:
            response = env.client.get(target)
        route.fulfill(
            status=response.status_code, headers=dict(response.headers), body=response.content
        )

    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get("GEORG_TEST_CHROME"))
        except sync_api.Error as exc:
            pytest.skip(f"no Chromium for Playwright: {exc}")
        page = browser.new_page()
        page.route("**/*", serve)
        page.goto(f"{base}/sermons/{env.sermon_id}")
        if scenario == "rejected-post":
            page.locator("input[name=base_revision_id]").evaluate("field => field.value = '0'")
            page.locator("#review-form button[type=submit]").click()
            page.wait_for_url(f"{base}/sermons/{env.sermon_id}/revisions")
        page.evaluate("window.reprocessTestMarker = 'loaded'")
        if scenario == "dirty":
            page.locator("input[name=title]").fill("Unsaved title")
        env.queue.complete(leased.id, "worker")

        if scenario == "clean":
            page.wait_for_function("() => window.reprocessTestMarker === undefined", timeout=7000)
            assert page.locator("text=Reprocessing finished.").count() == 0
        else:
            page.wait_for_selector("text=Reprocessing finished.", timeout=7000)
            page.wait_for_timeout(100)
            assert page.evaluate("window.reprocessTestMarker") == "loaded"
            if scenario == "dirty":
                assert page.locator("input[name=title]").input_value() == "Unsaved title"
        browser.close()


def test_admin_can_select_recording_parts_and_reprocess(env: Env) -> None:
    with session_factory(env.engine).begin() as session:
        service = ServiceRepository(session).get(env.service_id)
        service.parts.append(
            SourcePartRow(
                position=1,
                ref="2.wav",
                name="2.wav",
                size=2_000,
                checksum="y",
                included=True,
            )
        )
        first_id = service.parts[0].id
    _login(env, username="root")
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    empty = env.client.post(
        f"/sermons/{env.sermon_id}/reprocess",
        data={"csrf_token": token, "manage_parts": "true"},
    )
    assert "Select at least one recording part" in empty.text
    assert _jobs(env, "process") == []
    response = env.client.post(
        f"/sermons/{env.sermon_id}/reprocess",
        data={
            "csrf_token": token,
            "manage_parts": "true",
            "included_part_ids": str(first_id),
        },
    )
    assert "Selected recording parts saved" in response.text
    assert _jobs(env, "process") == [{"service_id": env.service_id, "reprocess": True}]
    with session_factory(env.engine)() as session:
        parts = ServiceRepository(session).get(env.service_id).parts
        assert [part.included for part in parts] == [True, False]
        event = next(e for e in ActivityRepository(session).recent(10) if e.kind == "review")
        assert event.detail["included_parts"] == ["1.wav"]
        assert event.detail["excluded_parts"] == ["2.wav"]


def test_artifact_supports_range_requests(env: Env) -> None:
    _login(env)
    url = f"/artifacts/{env.audio_id}"
    full = env.client.get(url)
    assert full.status_code == 200
    assert full.content == AUDIO
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["content-type"] == "audio/mpeg"
    part = env.client.get(url, headers={"Range": "bytes=100-199"})
    assert part.status_code == 206
    assert part.content == AUDIO[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(AUDIO)}"
    tail = env.client.get(url, headers={"Range": "bytes=-10"})
    assert tail.content == AUDIO[-10:]
    assert env.client.get(url, headers={"Range": "bytes=99999-"}).status_code == 416
    assert env.client.get("/artifacts/999").status_code == 404


def test_jobs_page_and_discover(env: Env) -> None:
    _login(env)
    job_id = env.queue.enqueue("process_service", {"service_id": 1}, max_attempts=1)
    leased = env.queue.lease("w")
    assert leased is not None
    env.queue.fail(job_id, "w", "ffmpeg exploded")
    token = _csrf(env.client, "/activity")
    assert "ffmpeg exploded" in env.client.get("/activity").text
    response = env.client.post("/activity/discover", data={"csrf_token": token})
    assert "Checking for new recordings" in response.text
    env.client.post("/activity/discover", data={"csrf_token": token})
    assert _jobs(env, "discover") == [{}]
    html = env.client.get("/activity/queue").text
    assert "Checking for new recordings" in html
    assert "<summary>details</summary>" in html


def test_htmx_is_served_locally(env: Env) -> None:
    response = env.client.get("/static/htmx.min.js")
    assert response.status_code == 200
    assert "htmx" in response.text


def test_review_page_plays_one_player_at_a_time(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert '<script src="/static/review.js" defer></script>' in html
    script = env.client.get("/static/review.js")
    assert script.status_code == 200
    assert 'document.addEventListener("play", function (event) {' in script.text
    assert 'querySelectorAll("audio, video")' in script.text
    assert "}, true);" in script.text


def test_review_page_says_where_derived_fields_came_from(env: Env) -> None:
    with session_factory(env.engine).begin() as s:
        SermonRepository(s).add_revision(
            env.sermon_id,
            author="system",
            boundaries=BOUNDS,
            metadata=META.model_copy(update={"occasion": "All Saints' Day"}),
            transcript_markdown="# Saints",
            field_origins={
                "scripture": "scripture-1/llm: local model picked Gospel",
                "occasion": "rules-4/document text: bulletin.docx",
            },
        )
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Scripture from scripture-1/llm: local model picked Gospel" in html
    assert "Occasion from rules-4/document text: bulletin.docx" in html


def _other_sermon(env: Env, ref: str, when: date, preacher: str) -> None:
    item = SourceItem(
        source_type="local_folder",
        source_ref=ref,
        parts=(SourcePart(ref=f"{ref}.wav", name="1.wav"),),
        service_date=when,
    )
    with session_factory(env.engine).begin() as s:
        service, _ = ServiceRepository(s).add_discovered(item)
        sermons = SermonRepository(s)
        sermon = sermons.create(service.id)
        sermons.add_revision(
            sermon.id,
            author="system",
            boundaries=BOUNDS,
            metadata=SermonMetadata(preacher=preacher),
        )


def test_review_page_without_preacher_suggestions(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert 'name="preacher" value="Eric">' in html
    assert "<datalist" not in html and "preacher-pick" not in html


@pytest.mark.parametrize(
    "env", [{"preachers": ["The Rev. Seed", "Pastor Jane", "Eric"]}], indirect=True
)
def test_review_page_suggests_preachers(env: Env) -> None:
    _other_sermon(env, "old", date(2025, 1, 5), "Pastor Old")
    _other_sermon(env, "jane", date(2026, 10, 25), "Pastor Jane")
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert (
        """<select id="preacher-pick" hidden data-recent='["Pastor Jane"]'"""
        """ data-others='["Pastor Old", "The Rev. Seed", "Eric"]'></select>"""
    ) in html
    assert 'name="preacher" value="Eric" list="preacher-suggestions" autocomplete="off">' in html
    assert (
        '<datalist id="preacher-suggestions"><option value="Pastor Jane">'
        '<option value="Pastor Old"><option value="The Rev. Seed"><option value="Eric">'
        "</datalist>"
    ) in html


@pytest.mark.parametrize(
    "env", [{"hidden_fields": ["preacher"], "preachers": ["The Rev. Seed"]}], indirect=True
)
def test_hidden_preacher_renders_nothing(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert 'name="preacher"' not in html and "<datalist" not in html
    response = env.client.post(
        f"/sermons/{env.sermon_id}/revisions", data=_form(env, title="All Saints")
    )
    assert "Saved revision" in response.text
    with session_factory(env.engine)() as s:
        sermons = SermonRepository(s)
        revision = sermons.current_revision(env.sermon_id)
        assert revision is not None and sermons.metadata(revision).preacher == "Eric"


WORDPRESS = {"outputs": [{"name": "website", "type": "wordpress", "options": {}}]}


class _FakeSite:
    def __init__(self, posts: list[dict[str, str]] | None, preachers: tuple[str, ...] = ()) -> None:
        self.posts = posts
        self.preachers = list(preachers)
        self.calls: list[tuple[date, date]] = []

    def preacher_names(self) -> list[str]:
        if self.posts is None:
            raise ModuleError("site unreachable")
        return self.preachers

    def sermons_between(self, first: date, last: date) -> list[dict[str, str]]:
        self.calls.append((first, last))
        if self.posts is None:
            raise ModuleError("site unreachable")
        return [{"date": "2026-11-01", **p} for p in self.posts]


@pytest.mark.parametrize("env", [WORDPRESS], indirect=True)
def test_review_warns_about_another_sermon_on_the_date(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = [{"id": "8216", "title": "Old &lt;sermon&gt;", "link": "https://church.example/old/"}]
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: _FakeSite(posts))
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Published outside Georg Media for this date" in html
    assert '<a href="https://church.example/old/">Old &amp;lt;sermon&amp;gt;</a>' in html


@pytest.mark.parametrize("env", [{**WORDPRESS, "preachers": ["The Rev. Seed"]}], indirect=True)
def test_review_offers_the_websites_preachers(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _other_sermon(env, "jane", date(2026, 10, 25), "Pastor Jane")
    site = _FakeSite([], ("Rev. Site", "Pastor Jane", "The Rev. Seed"))
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: site)
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert """data-recent='["Pastor Jane"]' data-others='["The Rev. Seed", "Rev. Site"]'""" in html


@pytest.mark.parametrize("env", [WORDPRESS], indirect=True)
def test_review_ignores_its_own_publication(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    with session_factory(env.engine).begin() as s:
        pubs = PublicationRepository(s)
        pub = pubs.prepare(env.sermon_id, "website", env.revision_id, "georg:test:sermon-1:website")
        pub.external_id = "8216"
    posts = [{"id": "8216", "title": "Ours", "link": "https://church.example/ours/"}]
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: _FakeSite(posts))
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Published outside Georg Media" not in html


@pytest.mark.parametrize("env", [WORDPRESS], indirect=True)
def test_review_loads_when_the_site_is_unreachable(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: _FakeSite(None))
    _login(env)
    response = env.client.get(f"/sermons/{env.sermon_id}")
    assert response.status_code == 200
    assert "Couldn't check the website for another sermon on this date." in response.text


def test_review_without_wordpress_output_does_no_lookup(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("no lookup expected")

    monkeypatch.setattr("georg.web.app.build_output", fail)
    _login(env)
    assert "Published outside Georg Media" not in env.client.get(f"/sermons/{env.sermon_id}").text


def _add_service(env: Env, day: date, ref: str) -> int:
    item = SourceItem(
        source_type="local_folder",
        source_ref=ref,
        parts=(SourcePart(ref=f"{ref}.wav", name=f"{ref}.wav", size=1, checksum=ref),),
        title=ref,
        service_date=day,
    )
    with session_factory(env.engine).begin() as s:
        service, _ = ServiceRepository(s).add_discovered(item)
        return service.id


@pytest.mark.parametrize("env", [WORDPRESS], indirect=True)
def test_services_list_marks_dates_the_website_already_has(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = _add_service(env, date(2026, 10, 25), "SPX 10.25.26")
    site = _FakeSite([{"id": "8216", "title": "Old sermon", "link": "https://church.example/old/"}])
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: site)
    _login(env)
    html = env.client.get("/services").text
    marker = f'href="https://church.example/old/" data-same-date="{env.service_id}"'
    assert f'<a class="badge warning" {marker}' in html
    assert "Published outside Georg Media for this date: Old sermon" in html
    assert f'data-same-date="{other}"' not in html
    assert site.calls == [(date(2026, 10, 25), date(2026, 11, 1))]

    env.client.get("/services")
    env.client.get(f"/sermons/{env.sermon_id}")
    assert len(site.calls) == 2  # the list reload is cached; the review page asks for its day


@pytest.mark.parametrize("env", [WORDPRESS], indirect=True)
def test_services_list_renders_without_markers_when_the_site_is_unreachable(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _FakeSite(None)
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: site)
    _login(env)
    for _ in range(2):
        response = env.client.get("/services")
        assert response.status_code == 200
        assert "data-same-date" not in response.text
        assert "SPX 11.01.26" in response.text
    assert len(site.calls) == 1  # the failure is cached too


@pytest.mark.parametrize("env", [WORDPRESS], indirect=True)
def test_service_page_warns_about_another_sermon_on_the_date(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_id = _add_service(env, date(2026, 11, 1), "SPX 11.01.26 second")
    posts = [{"id": "8216", "title": "Old sermon", "link": "https://church.example/old/"}]
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: _FakeSite(posts))
    _login(env)
    html = env.client.get(f"/services/{service_id}").text
    assert "Published outside Georg Media for this date:" in html
    assert '<a href="https://church.example/old/">Old sermon</a>' in html


def test_review_page_guards_approve_against_unsaved_edits(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert '<button type="button" id="revert-form" disabled>Revert</button>' in html
    assert 'id="unsaved-note" role="status" hidden' in html
    assert "Save or revert your changes first" in html
    assert '<button type="submit" data-needs-saved>Approve revision 1 and publish</button>' in html
    script = env.client.get("/static/review.js").text
    assert "defaultValue" in script and "data-needs-saved" in script

    _approve(env)
    fragment = env.client.get(f"/sermons/{env.sermon_id}/publish-status").text
    assert '<button type="submit" data-needs-saved >Publish again</button>' in fragment


def test_approve_ignores_unsaved_form_fields(env: Env) -> None:
    _login(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    env.client.post(
        f"/sermons/{env.sermon_id}/approve",
        data={"csrf_token": token, "revision_id": str(env.revision_id), "preacher": "Unsaved"},
    )
    with session_factory(env.engine).begin() as s:
        sermons = SermonRepository(s)
        revision = sermons.current_revision(env.sermon_id)
        assert revision is not None and revision.id == env.revision_id
        assert sermons.metadata(revision).preacher != "Unsaved"
        approval = sermons.current_approval(env.sermon_id)
        assert approval is not None and approval.revision_id == env.revision_id


def test_unsaved_edits_disable_approve_in_a_browser(env: Env) -> None:
    """Drives review.js in headless Chromium (needs Playwright, e.g.
    `uv run --with playwright pytest -k browser`; GEORG_TEST_CHROME picks the binary)."""
    sync_api = pytest.importorskip("playwright.sync_api")
    _login(env)
    base = "http://testserver"  # the host TestClient renders into static URLs

    def serve(route: Any) -> None:
        url = urlsplit(route.request.url)
        response = env.client.get(url.path + (f"?{url.query}" if url.query else ""))
        route.fulfill(
            status=response.status_code, headers=dict(response.headers), body=response.content
        )

    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get("GEORG_TEST_CHROME"))
        except sync_api.Error as exc:
            pytest.skip(f"no Chromium for Playwright: {exc}")
        page = browser.new_page()
        page.route("**/*", serve)
        page.goto(f"{base}/sermons/{env.sermon_id}")
        approve = page.locator("button[data-needs-saved]")
        revert = page.locator("#revert-form")
        note = page.locator("#unsaved-note")
        preacher = page.locator("input[name=preacher]")
        original = preacher.input_value()
        assert approve.is_enabled() and revert.is_disabled() and note.is_hidden()

        preacher.fill("Someone else")
        assert approve.is_disabled() and revert.is_enabled() and note.is_visible()
        preacher.fill(original)
        assert approve.is_enabled() and revert.is_disabled() and note.is_hidden()

        service_date = page.locator("input[name=service_date]").input_value()
        page.locator("input[name=title]").fill("Edited")
        page.locator("#f-transcript").fill("New words")
        page.locator("input[name=service_date]").fill("2026-11-02")
        assert approve.is_disabled()
        revert.click()
        assert page.locator("input[name=title]").input_value() != "Edited"
        assert page.locator("#f-transcript").input_value() != "New words"
        assert page.locator("input[name=service_date]").input_value() == service_date
        assert approve.is_enabled() and note.is_hidden()
        browser.close()


@pytest.mark.parametrize(("post_page", "edit"), [(False, False), (False, True), (True, False)])
def test_idle_shutdown_replaces_the_page_in_a_browser(
    env: Env, post_page: bool, edit: bool
) -> None:
    """Drives idle.js in headless Chromium (see the browser test above for running it).
    It warns about unsaved changes after an edit or on a rejected save's page, not otherwise."""
    sync_api = pytest.importorskip("playwright.sync_api")
    _login(env)
    base = "http://testserver"
    offline: list[bool] = []
    status_polls = 0

    def serve(route: Any) -> None:
        nonlocal status_polls
        url = urlsplit(route.request.url)
        if url.path == "/idle-status":
            status_polls += 1
            if offline or status_polls == 2:
                route.abort()
            else:
                route.fulfill(
                    status=200,
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"enabled": True, "busy": False, "seconds_left": 0}),
                )
            return
        target = url.path + (f"?{url.query}" if url.query else "")
        if route.request.method == "POST":
            response = env.client.post(
                target,
                content=route.request.post_data or "",
                headers={"Content-Type": route.request.headers.get("content-type", "")},
            )
        else:
            response = env.client.get(target)
        route.fulfill(
            status=response.status_code, headers=dict(response.headers), body=response.content
        )

    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get("GEORG_TEST_CHROME"))
        except sync_api.Error as exc:
            pytest.skip(f"no Chromium for Playwright: {exc}")
        page = browser.new_page()
        page.add_init_script(
            "const realSetTimeout = window.setTimeout;"
            "window.setTimeout = function(fn, delay, ...args) {"
            "  if (delay === 10000 || delay === 1000) delay = 10;"
            "  return realSetTimeout(fn, delay, ...args);"
            "};"
        )
        page.route("**/*", serve)
        page.goto(f"{base}/sermons/{env.sermon_id}")
        if post_page:
            page.locator("input[name=base_revision_id]").evaluate("field => field.value = '0'")
            page.locator("#review-form button[type=submit]").click()
            page.wait_for_url(f"{base}/sermons/{env.sermon_id}/revisions")
            assert page.locator("meta[name=georg-page-method]").get_attribute("content") == "POST"
        page.wait_for_selector("#idle-banner:not([hidden])")
        wait_until = time.monotonic() + 2
        while status_polls < 3 and time.monotonic() < wait_until:
            page.wait_for_timeout(10)
        assert status_polls >= 3, "the poll after the transient failure did not recover"
        assert page.locator("form").count() > 0
        assert page.locator("h1").inner_text() != "Georg turned off"
        if edit:
            page.locator("input[name=title]").fill("Edited")

        offline.append(True)
        page.wait_for_selector("text=Georg turned off")
        unsaved = page.locator("text=Unsaved changes on the previous page were not saved.")
        assert unsaved.count() == (1 if edit or post_page else 0)
        assert page.locator("h1").inner_text() == "Georg turned off"
        assert "because nothing was happening" in page.locator("main").inner_text()
        assert page.locator("form").count() == 0
        restart = page.locator("a.restart")
        target = "/" if post_page else f"/sermons/{env.sermon_id}"
        assert restart.inner_text() == "Start Georg again"
        assert restart.get_attribute("href") == (target if post_page else f"{base}{target}")
        assert page.url == f"{base}{target}"
        browser.close()


@pytest.mark.parametrize(
    ("signal", "edit"), [("broadcast", False), ("broadcast", True), ("storage", False)]
)
def test_idle_shutdown_revives_on_an_alive_signal_in_a_browser(
    env: Env, signal: str, edit: bool
) -> None:
    """A sibling tab that still reaches Georg tells turned-off tabs it is alive. A clean
    turned-off tab reloads itself; one that had unsaved edits only offers a reload link.
    Turned-off tabs must not keep polling the network while they wait for that signal."""
    sync_api = pytest.importorskip("playwright.sync_api")
    _login(env)
    base = "http://testserver"
    offline: list[bool] = []
    polls_after_shutdown: list[int] = []

    def serve(route: Any) -> None:
        url = urlsplit(route.request.url)
        if url.path == "/idle-status":
            if offline:
                route.abort()
                polls_after_shutdown.append(1)
            else:
                route.fulfill(
                    status=200,
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"enabled": True, "busy": False, "seconds_left": 0}),
                )
            return
        response = env.client.get(url.path + (f"?{url.query}" if url.query else ""))
        route.fulfill(
            status=response.status_code, headers=dict(response.headers), body=response.content
        )

    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get("GEORG_TEST_CHROME"))
        except sync_api.Error as exc:
            pytest.skip(f"no Chromium for Playwright: {exc}")
        context = browser.new_context()
        context.add_init_script(
            "const realSetTimeout = window.setTimeout;"
            "window.setTimeout = function(fn, delay, ...args) {"
            "  if (delay === 10000 || delay === 1000) delay = 10;"
            "  return realSetTimeout(fn, delay, ...args);"
            "};"
        )
        context.route("**/*", serve)
        page = context.new_page()
        page.goto(f"{base}/sermons/{env.sermon_id}")
        page.wait_for_selector("#idle-banner:not([hidden])")
        if edit:
            page.locator("input[name=title]").fill("Edited")
        offline.append(True)
        page.wait_for_selector("text=Georg turned off")
        polls_after_shutdown.clear()
        page.wait_for_timeout(300)
        assert polls_after_shutdown == [], "the turned-off tab kept polling /idle-status"

        sibling = context.new_page()
        sibling.goto(f"{base}/sermons/{env.sermon_id}")
        if signal == "broadcast":
            sibling.evaluate("new BroadcastChannel('georg-alive').postMessage('alive')")
        else:
            sibling.evaluate("localStorage.setItem('georg-alive', String(Date.now()))")

        if edit:
            page.wait_for_selector("text=Georg is running again in another tab.")
            assert page.locator("h1").inner_text() == "Georg turned off"
            unsaved = page.locator("text=Unsaved changes on the previous page were not saved.")
            assert unsaved.count() == 1
            assert page.locator("a.restart").inner_text() == "Reload this page"
            assert page.locator("form").count() == 0
            sibling.close()
            polls_after_shutdown.clear()
            page.wait_for_timeout(300)
            assert polls_after_shutdown == [], "the turned-off tab polled after the alive signal"
        else:
            page.wait_for_selector("form")
            assert page.locator("h1").inner_text() != "Georg turned off"
            assert page.url == f"{base}/sermons/{env.sermon_id}"
        browser.close()


@pytest.mark.parametrize("env", [{"preachers": ["The Rev. Seed"]}], indirect=True)
def test_preacher_dropdown_in_a_browser(env: Env) -> None:
    """Drives the preacher dropdown in review.js (see the test above for running it)."""
    sync_api = pytest.importorskip("playwright.sync_api")
    _other_sermon(env, "jane", date(2026, 10, 25), "Pastor Jane")
    _other_sermon(env, "eric", date(2026, 10, 18), "Eric")
    _other_sermon(env, "old", date(2025, 1, 5), "Pastor Old")
    _login(env)

    def serve(route: Any) -> None:
        url = urlsplit(route.request.url)
        response = env.client.get(url.path + (f"?{url.query}" if url.query else ""))
        route.fulfill(
            status=response.status_code, headers=dict(response.headers), body=response.content
        )

    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get("GEORG_TEST_CHROME"))
        except sync_api.Error as exc:
            pytest.skip(f"no Chromium for Playwright: {exc}")
        page = browser.new_page()
        page.route("**/*", serve)
        page.goto(f"http://testserver/sermons/{env.sermon_id}")
        pick = page.locator("#preacher-pick")
        preacher = page.locator("input[name=preacher]")
        approve = page.locator("button[data-needs-saved]")

        def labels() -> list[str]:
            return [o.strip() for o in pick.locator("option").all_inner_texts()]

        assert pick.is_visible() and preacher.is_hidden()
        assert pick.input_value() == "Eric"
        assert labels() == ["Pastor Jane", "Eric", "More preachers…", "New preacher…"]

        pick.select_option(label="Pastor Jane")
        assert preacher.input_value() == "Pastor Jane" and approve.is_disabled()

        pick.select_option(label="More preachers…")
        assert labels() == [
            "Pastor Jane", "Eric", "Pastor Old", "The Rev. Seed", "New preacher…",
        ]  # fmt: skip
        assert pick.input_value() == "Pastor Jane"
        pick.select_option(label="The Rev. Seed")
        assert preacher.input_value() == "The Rev. Seed"

        pick.select_option(label="New preacher…")
        assert preacher.is_visible() and preacher.input_value() == "The Rev. Seed"
        preacher.fill("The Rev. Brand New")
        assert pick.input_value() == "\u0000new" and approve.is_disabled()

        page.locator("#revert-form").click()
        assert preacher.is_hidden() and preacher.input_value() == "Eric"
        assert pick.input_value() == "Eric" and approve.is_enabled()
        assert "More preachers…" in labels()

        page.evaluate(
            "const i = document.querySelector('input[name=preacher]'); i.defaultValue = 'Bulletin';"
            "i.dispatchEvent(new Event('input', {bubbles: true}))"
        )
        page.locator("#revert-form").click()
        pick.select_option(label="Pastor Jane")
        assert labels()[:3] == ["Bulletin", "Pastor Jane", "Eric"]
        pick.select_option(label="Bulletin")
        assert preacher.input_value() == "Bulletin" and approve.is_enabled()
        browser.close()


SITE_AND_PHONE = {
    "outputs": [
        {"name": "website", "type": "wordpress", "options": {}},
        {"name": "phone", "type": "unused"},
    ]
}


class _FakeBridgeSite(_FakeSite):
    def __init__(self, sending: set[str], edited: list[str] | None) -> None:
        super().__init__([])
        self.sending, self.edited = sending, edited
        self.name, self.renditions, self.wants_transcript = "website", frozenset(), True

    def fields_to_send(self, request: Any) -> frozenset[str]:
        assert request.previous is not None
        return frozenset(self.sending)

    def site_status(self, key: str, written_at: datetime | None = None) -> dict[str, Any]:
        if self.edited is None:
            raise ModuleError("site unreachable")
        at = datetime(2026, 11, 13, 16, 55, tzinfo=UTC)
        return {"edited": self.edited, "modified_by": "Owner", "modified_at": at}

    def field_label(self, field: str) -> str:
        labels = {"terms:ctc_sermon_book": "scripture", "terms:ctc_sermon_speaker": "speaker"}
        return labels.get(field, field)


def _published_website(env: Env, *, conflict: list[str] | None = None) -> None:
    _publication(env, "website")
    if conflict:
        with session_factory(env.engine).begin() as s:
            pubs = PublicationRepository(s)
            pub = pubs.find(env.sermon_id, "website")
            assert pub is not None
            pubs.mark_conflict(pub.id, "edited", fields=conflict, by="Owner", at=None)


@pytest.mark.parametrize("env", [SITE_AND_PHONE], indirect=True)
def test_published_sermon_approves_and_updates_the_website(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _FakeBridgeSite({"terms:ctc_sermon_speaker"}, [])
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: site)
    _published_website(env)
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert ">Approve</button>" in html and "and publish</button>" not in html
    assert "Approving will also update on the website: Speaker." in html
    assert "<summary>Update website…</summary>" in html
    assert "Would send: speaker." in html and "Approve revision 1 first." in html
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    env.client.post(
        f"/sermons/{env.sermon_id}/approve",
        data={"csrf_token": token, "revision_id": str(env.revision_id)},
    )
    assert _jobs(env, "publish") == [
        {"sermon_id": env.sermon_id, "revision_id": env.revision_id, "approver": "rev"}
    ]
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Approving will also update" not in html

    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert ">Update website</button>" in html and "Skip these fields" not in html
    env.client.post(
        f"/sermons/{env.sermon_id}/publish", data={"csrf_token": token, "website": "website"}
    )
    assert _jobs(env, "publish")[-1] == {
        "sermon_id": env.sermon_id,
        "revision_id": env.revision_id,
        "targets": ["website"],
        "approver": "rev",
    }


@pytest.mark.parametrize("env", [SITE_AND_PHONE], indirect=True)
def test_approve_says_what_it_sends_to_the_website(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _FakeBridgeSite(set(), [])
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: site)
    _published_website(env)
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Approving won't change the website." in html

    site.sending, site.edited = {"content", "title"}, ["content"]
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert (
        "Approving will also update on the website: Content, Title."
        " Not sent while edited there: Content." in html
    )

    site.edited = None
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Couldn't check what approving will send to the website." in html


@pytest.mark.parametrize("env", [SITE_AND_PHONE], indirect=True)
def test_conflict_shows_who_edited_and_offers_skip_or_overwrite(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _FakeBridgeSite({"title", "terms:ctc_sermon_book"}, ["terms:ctc_sermon_book"])
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: site)
    _approve(env)
    _published_website(env, conflict=["terms:ctc_sermon_book"])
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert 'data-output="website">Website edited: needs decision<' in html
    assert re.search(r"Content was edited on the website \(Nov 13, 2026 [^,]+, by Owner\)", html)
    assert "by Owner): scripture." in html
    assert "Would send: scripture, title." in html
    assert ">Skip these fields</button>" in html and ">Overwrite on website</button>" in html
    assert 'name="confirm" value="yes" required' in html

    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    form = {"csrf_token": token, "website": "website", "fields": "terms:ctc_sermon_book"}
    env.client.post(f"/sermons/{env.sermon_id}/publish", data={**form, "decision": "skip"})
    assert _jobs(env, "publish")[-1] == {
        "sermon_id": env.sermon_id,
        "revision_id": env.revision_id,
        "targets": ["website"],
        "approver": "rev",
        "skip": ["terms:ctc_sermon_book"],
    }
    response = env.client.post(
        f"/sermons/{env.sermon_id}/publish", data={**form, "decision": "overwrite"}
    )
    assert "Confirm that the website&#39;s edits may be overwritten." in response.text
    assert len(_jobs(env, "publish")) == 1
    env.client.post(
        f"/sermons/{env.sermon_id}/publish",
        data={**form, "decision": "overwrite", "confirm": "yes"},
    )
    assert _jobs(env, "publish")[-1] == {
        "sermon_id": env.sermon_id,
        "revision_id": env.revision_id,
        "targets": ["website"],
        "approver": "rev",
        "overwrite": ["terms:ctc_sermon_book"],
    }


@pytest.mark.parametrize("env", [SITE_AND_PHONE], indirect=True)
def test_recorded_conflict_shows_when_the_website_is_unreachable(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _FakeBridgeSite(set(), None)
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: site)
    _approve(env)
    _published_website(env, conflict=["title"])
    _login(env)
    response = env.client.get(f"/sermons/{env.sermon_id}")
    assert response.status_code == 200
    assert "Couldn't check the website for edits." in response.text
    assert "Content was edited on the website (by Owner): title." in response.text
    assert ">Skip these fields</button>" in response.text


def _age(env: Env, service_id: int, days: float) -> None:
    with session_factory(env.engine).begin() as s:
        ServiceRepository(s).get(service_id).discovered_at = utcnow() - timedelta(days=days)


def test_services_list_shows_recent_and_attention_only(env: Env) -> None:
    old = _add_service(env, date(2026, 9, 6), "SPX 09.06.26")
    edge = _add_service(env, date(2026, 10, 11), "SPX 10.11.26")
    failed = _add_service(env, date(2026, 9, 13), "SPX 09.13.26")
    for service_id, days in ((env.service_id, 90), (old, 30.01), (edge, 29.99), (failed, 31)):
        _age(env, service_id, days)
    job_id = env.queue.enqueue("process", {"service_id": failed})
    assert env.queue.lease("w") is not None
    env.queue.fail(job_id, "w", "boom", retryable=False)
    _login(env)
    html = env.client.get("/services").text
    assert f'data-status="{env.service_id}">Needs review<' in html
    assert f'data-status="{old}"' not in html
    assert f'data-status="{edge}"' in html
    assert f'data-status="{failed}">Processing failed<' in html
    assert 'href="/services?all=1">All services (1 hidden)</a>' in html
    every = env.client.get("/services?all=1").text
    assert f'data-status="{old}"' in every and "Show only recent ones" in every


@pytest.mark.parametrize("env", [WORDPRESS], indirect=True)
def test_services_list_hides_old_reviews_published_outside_georg(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = [{"id": "8216", "title": "Old sermon", "link": "https://church.example/old/"}]
    monkeypatch.setattr("georg.web.app.build_output", lambda *a, **k: _FakeSite(posts))
    _login(env)
    _age(env, env.service_id, 29)
    assert f'data-status="{env.service_id}">Needs review<' in env.client.get("/services").text
    _age(env, env.service_id, 31)
    assert f'data-status="{env.service_id}"' not in env.client.get("/services").text


def test_purged_service_page_hides_audio_and_publishing(env: Env) -> None:
    with session_factory(env.engine).begin() as s:
        ServiceRepository(s).get(env.service_id).purged_at = utcnow()
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert 'id="purged"' in html and "Files removed after 60 days" in html
    assert "<audio" not in html and "and publish</button>" not in html
    assert f'data-purged="{env.service_id}"' in env.client.get("/services?all=1").text


def test_reprocess_button_only_where_it_works(env: Env) -> None:
    _login(env, username="root")
    with session_factory(env.engine).begin() as s:
        PublicationRepository(s).prepare(env.sermon_id, "website", env.revision_id, "georg:t:k")
    assert "Reprocess with selected parts" not in env.client.get(f"/sermons/{env.sermon_id}").text
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(f"/sermons/{env.sermon_id}/reprocess", data={"csrf_token": token})
    assert "reprocessing would replace it" in response.text
    response = env.client.post(
        f"/sermons/{env.sermon_id}/reprocess",
        data={"csrf_token": token, "manage_parts": "true"},
    )
    assert "reprocessing would replace it" in response.text
    assert _jobs(env, "process") == []
    with session_factory(env.engine).begin() as s:
        ServiceRepository(s).get(env.service_id).purged_at = utcnow()
    assert "Reprocess with selected parts" in env.client.get(f"/sermons/{env.sermon_id}").text
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    env.client.post(f"/sermons/{env.sermon_id}/reprocess", data={"csrf_token": token})
    assert len(_jobs(env, "process")) == 1


def test_invalid_timezone_falls_back_to_utc() -> None:
    assert _configured_zone("not/a-timezone").key == "UTC"


def test_church_year_starts_on_advent_1() -> None:
    assert _first_sunday_in_advent(2022) == date(2022, 11, 27)
    assert _first_sunday_in_advent(2023) == date(2023, 12, 3)
    assert _first_sunday_in_advent(2026) == date(2026, 11, 29)
    assert _church_year_start(date(2026, 12, 17)) == date(2026, 11, 29)
    assert _church_year_start(date(2026, 11, 20)) == date(2025, 11, 30)
    assert _church_year_start(date(2026, 11, 29)) == date(2026, 11, 29)
    assert _church_year_start(date(2026, 11, 28)) == date(2025, 11, 30)
    assert _is_in_current_church_year(date(2026, 12, 17), date(2026, 12, 17))
    assert not _is_in_current_church_year(date(2026, 12, 18), date(2026, 12, 17))
    assert not _is_in_current_church_year(date(2027, 1, 1), date(2026, 12, 17))


def test_dashboard_shows_cards_recent_services_and_processing(env: Env) -> None:
    _login(env)
    job_id = env.queue.enqueue("process", {"service_id": env.service_id})
    html = env.client.get("/").text
    assert "<h1>Dashboard</h1>" in html
    assert "Services this church year" in html
    assert "Sermons published" in html
    assert "SPX 11.01.26" in html  # recent services
    assert "Needs review" in html
    assert 'href="/services?attention=1"' in html
    assert f'href="/services/{env.service_id}">' in html
    assert "2026-11-01" in html and "SPX 11.01.26" in html
    assert "Processing" in html  # the processing card lists the queued job
    env.queue.cancel(job_id)
    html = env.client.get("/").text
    assert "processing-card" not in html


def test_services_attention_filter_is_obvious_and_only_shows_attention(env: Env) -> None:
    _login(env)
    html = env.client.get("/services?attention=1").text
    assert "Only services needing attention" in html
    assert 'href="/services">Show the full services list</a>' in html
    assert f'data-status="{env.service_id}">Needs review<' in html


def test_attention_filter_includes_matches_beyond_the_normal_limit(env: Env) -> None:
    base = date(2026, 11, 2)
    with session_factory(env.engine).begin() as s:
        s.add_all(
            Service(
                source_type="local_folder",
                source_ref=f"filler-{n}",
                title=f"Filler {n}",
                service_date=base + timedelta(days=n),
                status_summary="Published",
            )
            for n in range(200)
        )
    _login(env)
    html = env.client.get("/services?attention=1").text
    assert f'data-status="{env.service_id}">Needs review<' in html
    assert "Filler" not in html


def test_dashboard_hides_health_from_non_admins(env: Env) -> None:
    _login(env, "rev")
    html = env.client.get("/").text
    assert "<h1>Dashboard</h1>" in html
    assert "Data directory" not in html
    _login(env, "root")
    assert "Data directory" in env.client.get("/").text


def test_services_list_moved_to_services(env: Env) -> None:
    _login(env)
    page = env.client.get("/services")
    assert page.status_code == 200
    assert "SPX 11.01.26" in page.text
    assert 'href="/services?all=1"' in page.text or "All services" not in page.text


def test_activity_page_lists_events_and_filters(env: Env) -> None:
    _login(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    env.client.post(
        f"/sermons/{env.sermon_id}/approve",
        data={"csrf_token": token, "revision_id": str(env.revision_id), "note": ""},
    )
    with session_factory(env.engine)() as s:
        from georg.db.repositories import ActivityRepository

        event = next(e for e in ActivityRepository(s).recent(10) if e.kind == "review")
    assert event.message.startswith("rev approved revision")
    assert event.detail["approver"] == "rev"
    html = env.client.get("/activity").text
    assert "<h1>Activity</h1>" in html
    assert "approved revision" in html
    assert "Now running and queued" in html
    assert "What Georg Media did" in html
    reviews = env.client.get("/activity?kind=review").text
    assert "approved revision" in reviews
    discovery = env.client.get("/activity?kind=discovery").text
    assert "approved revision" not in discovery
    nothing = env.client.get("/activity?errors=on").text
    assert "approved revision" not in nothing


def test_activity_hides_raw_payloads_behind_a_details_toggle(env: Env) -> None:
    _login(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    env.client.post(
        f"/sermons/{env.sermon_id}/approve",
        data={"csrf_token": token, "revision_id": str(env.revision_id), "note": ""},
    )
    html = env.client.get("/activity").text
    assert "<details" in html and "<summary>details</summary>" in html
    # the JSON itself only shows when the toggle is opened
    assert html.index("<summary>details</summary>") < html.index("revision_id")


def test_failed_events_stand_out_on_the_activity_page(env: Env) -> None:
    with session_factory(env.engine).begin() as s:
        from georg.db.repositories import ActivityRepository

        ActivityRepository(s).record("publish", "Publish to website failed: down", level="error")
    _login(env)
    html = env.client.get("/activity").text
    assert 'class="event-error"' in html
    assert "Publish to website failed: down" in env.client.get("/activity?errors=on").text
    assert "Publish to website failed" not in env.client.get("/activity?kind=review").text


def test_activity_hides_audit_entries_from_non_admins(env: Env) -> None:
    with session_factory(env.engine).begin() as s:
        from georg.db.repositories import AuditRepository

        AuditRepository(s).add(1, "user.role", "rev", {"old": "viewer", "new": "reviewer"})
    _login(env, "rev")
    assert "Role changed for rev" not in env.client.get("/activity").text
    assert "Role changed for rev" not in env.client.get("/activity?kind=users").text
    _login(env, "root")
    assert "Role changed for rev" in env.client.get("/activity").text
    assert "Role changed for rev" in env.client.get("/activity?kind=users").text
    assert "Role changed for rev" not in env.client.get("/activity?kind=discovery").text


def test_dashboard_names_the_service_of_render_and_publish_jobs(env: Env) -> None:
    _login(env)
    env.queue.enqueue("render", {"revision_id": env.revision_id})
    env.queue.enqueue("publish", {"sermon_id": env.sermon_id})
    html = env.client.get("/").text
    assert html.count("SPX 11.01.26") >= 2  # recent services plus both jobs
    processing = html[html.index("Processing") : html.index("Recent services")]
    assert processing.count("SPX 11.01.26") == 2


def test_title_repeat_hint_hidden_for_distinct_title(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert 'id="title-repeat-hint"' in html
    match = re.search(r'<p class="hint" id="title-repeat-hint"[^>]*>', html)
    assert match and "hidden" in match.group(0)


def test_title_repeat_hint_shown_when_title_restates_occasion(env: Env) -> None:
    with session_factory(env.engine).begin() as s:
        sermons = SermonRepository(s)
        revision = sermons.current_revision(env.sermon_id)
        assert revision is not None
        sermons.add_revision(
            env.sermon_id,
            author="system",
            boundaries=BOUNDS,
            metadata=SermonMetadata(title="Sermon for Easter", occasion="Easter", preacher="Eric"),
            transcript_markdown="x",
            field_origins={},
        )
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    match = re.search(r'<p class="hint" id="title-repeat-hint"[^>]*>', html)
    assert match and "hidden" not in match.group(0)
    assert "Leave blank" in html


def test_review_form_occasion_precedes_title_with_optional_note(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert html.index('id="f-occasion"') < html.index('id="f-title"')
    match = re.search(r'<p class="hint" id="title-optional-note"[^>]*>(.*?)</p>', html, re.S)
    assert match and "hidden" not in match.group(0)
    assert "leave blank" in match.group(1).lower()


def test_save_with_empty_title_succeeds(env: Env) -> None:
    _login(env)
    response = env.client.post(f"/sermons/{env.sermon_id}/revisions", data=_form(env, title=""))
    assert response.status_code == 200
    assert "Saved revision" in response.text
    with session_factory(env.engine)() as s:
        sermons = SermonRepository(s)
        revision = sermons.current_revision(env.sermon_id)
        assert revision is not None
        assert sermons.metadata(revision).title is None


def test_title_repeats_occasion_matching() -> None:
    from georg.web.forms import title_repeats_occasion

    assert title_repeats_occasion("Easter", "Easter")
    assert title_repeats_occasion("sermon for easter", "Easter")
    assert title_repeats_occasion("Sermon on the Mount", "", "the mount")
    assert title_repeats_occasion("Advent", "", "Advent")
    assert not title_repeats_occasion("He is Risen", "Easter")
    assert not title_repeats_occasion("", "Easter")
    assert not title_repeats_occasion("Easter People", "Easter")
    assert not title_repeats_occasion("Sermon for Easter Sunday", "Easter")


def test_approve_redirects_to_publish_status_anchor(env: Env) -> None:
    _login(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/approve",
        data={"csrf_token": token, "revision_id": str(env.revision_id)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/sermons/{env.sermon_id}#publish-status"


def test_publish_redirects_to_publish_status_anchor(env: Env) -> None:
    _login(env)
    _approve(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/publish",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/sermons/{env.sermon_id}#publish-status"


def test_publish_error_redirect_keeps_publish_status_anchor(env: Env) -> None:
    _login(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/publish",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/sermons/{env.sermon_id}#publish-status"


VIDEO_OUTPUTS = {
    "outputs": [{"name": "yt", "type": "youtube", "options": {"video_mode": "sermon_and_readings"}}]
}


def test_review_hides_reading_spans_and_video_by_default(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Scripture reading spans" not in html
    assert "Rendered video" not in html
    assert "<video" not in html


@pytest.mark.parametrize("env", [VIDEO_OUTPUTS], indirect=True)
def test_reading_spans_save_and_round_trip(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Scripture reading spans" in html
    assert "+ Add reading" in html

    form = _form(
        env,
        reading_0_label="Romans 5:1-11",
        reading_0_start="0:04:00",
        reading_0_end="0:07:30",
        reading_1_label="Matthew 5:1-12",
        reading_1_start="0:08:00.5",
        reading_1_end="0:12:00",
    )
    response = env.client.post(
        f"/sermons/{env.sermon_id}/revisions", data=form, follow_redirects=False
    )
    assert response.status_code == 303

    with session_factory(env.engine)() as s:
        revision = SermonRepository(s).current_revision(env.sermon_id)
        assert revision is not None
        spans = SermonRepository(s).metadata(revision).extra["video_readings"]
    assert spans == [
        {"label": "Romans 5:1-11", "start_ms": 240_000, "end_ms": 450_000},
        {"label": "Matthew 5:1-12", "start_ms": 480_500, "end_ms": 720_000},
    ]
    assert _jobs(env, "render") == [{"revision_id": revision.id}]

    reloaded = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Romans 5:1-11" in reloaded
    assert 'value="0:04:00"' in reloaded
    assert 'value="0:08:00.5"' in reloaded
    assert 'value="0:12:00"' in reloaded


@pytest.mark.parametrize("env", [VIDEO_OUTPUTS], indirect=True)
def test_reading_spans_validation_errors(env: Env) -> None:
    _login(env)
    form = _form(
        env,
        reading_0_label="Romans 5:1-11",
        reading_0_start="0:10:00",
        reading_0_end="0:05:00",
    )
    response = env.client.post(f"/sermons/{env.sermon_id}/revisions", data=form)
    assert response.status_code == 400
    assert "the end must be after the start" in response.text
    assert 'value="Romans 5:1-11"' in response.text

    form = _form(env, reading_0_start="0:01:00", reading_0_end="0:02:00")
    response = env.client.post(f"/sermons/{env.sermon_id}/revisions", data=form)
    assert response.status_code == 400
    assert "the label or Scripture reference is required" in response.text

    form = _form(env, reading_0_label="bad time", reading_0_start="soon", reading_0_end="0:02:00")
    response = env.client.post(f"/sermons/{env.sermon_id}/revisions", data=form)
    assert response.status_code == 400
    assert "is not a time like" in response.text

    with session_factory(env.engine)() as s:
        assert len(SermonRepository(s).revisions(env.sermon_id)) == 1


@pytest.mark.parametrize("env", [VIDEO_OUTPUTS], indirect=True)
def test_blank_reading_rows_are_skipped(env: Env) -> None:
    _login(env)
    form = _form(env, reading_0_label="", reading_0_start="", reading_0_end="")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/revisions", data=form, follow_redirects=False
    )
    assert response.status_code == 303
    with session_factory(env.engine)() as s:
        assert len(SermonRepository(s).revisions(env.sermon_id)) == 1


def test_reading_spans_shown_when_saved_without_video_output(env: Env) -> None:
    with session_factory(env.engine).begin() as s:
        sermons = SermonRepository(s)
        current = sermons.current_revision(env.sermon_id)
        assert current is not None
        metadata = sermons.metadata(current).model_copy(
            update={
                "extra": {
                    "video_readings": [
                        {"label": "John 1:1-14", "start_ms": 60_000, "end_ms": 180_000}
                    ]
                }
            }
        )
        sermons.add_revision(
            env.sermon_id,
            author="system",
            boundaries=BOUNDS,
            metadata=metadata,
            transcript_markdown=current.transcript_markdown,
        )
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Scripture reading spans" in html
    assert "John 1:1-14" in html


@pytest.mark.parametrize("env", [VIDEO_OUTPUTS], indirect=True)
def test_reading_spans_removed_by_clearing_rows(env: Env) -> None:
    _login(env)
    form = _form(
        env,
        reading_0_label="Romans 5:1-11",
        reading_0_start="0:04:00",
        reading_0_end="0:07:30",
    )
    assert (
        env.client.post(
            f"/sermons/{env.sermon_id}/revisions", data=form, follow_redirects=False
        ).status_code
        == 303
    )
    form = _form(env, reading_0_label="", reading_0_start="", reading_0_end="")
    assert (
        env.client.post(
            f"/sermons/{env.sermon_id}/revisions", data=form, follow_redirects=False
        ).status_code
        == 303
    )
    with session_factory(env.engine)() as s:
        revision = SermonRepository(s).current_revision(env.sermon_id)
        assert revision is not None
        assert "video_readings" not in SermonRepository(s).metadata(revision).extra


def test_video_rendition_preview(env: Env, tmp_path: Path) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "<video" not in html

    store = LocalStore.for_data_dir(tmp_path / "data")
    clip = tmp_path / "sermon.mp4"
    clip.write_bytes(b"\x00" * 64)
    video_ref = store.put(clip, mime="video/mp4")
    with session_factory(env.engine).begin() as s:
        ArtifactRepository(s).add(
            env.service_id,
            "rendition",
            video_ref,
            storage_key=video_ref.sha256,
            meta={"name": "video_hq", "media_type": "video/mp4"},
        )
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "<video controls" in html
    assert "Rendered video" in html
    assert "video_hq" in html


@pytest.mark.parametrize("env", [VIDEO_OUTPUTS], indirect=True)
def test_reading_spans_keep_millisecond_precision(env: Env) -> None:
    _login(env)
    form = _form(
        env,
        reading_0_label="Romans 5:1-11",
        reading_0_start="0:04:00.123",
        reading_0_end="0:07:30.7",
    )
    assert (
        env.client.post(
            f"/sermons/{env.sermon_id}/revisions", data=form, follow_redirects=False
        ).status_code
        == 303
    )
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert 'value="0:04:00.123"' in html
    assert 'value="0:07:30.7"' in html
    # Saving again without touching the spans must not truncate the milliseconds.
    form = _form(env, title="Unrelated edit")
    assert (
        env.client.post(
            f"/sermons/{env.sermon_id}/revisions", data=form, follow_redirects=False
        ).status_code
        == 303
    )
    with session_factory(env.engine)() as s:
        revision = SermonRepository(s).current_revision(env.sermon_id)
        assert revision is not None
        spans = SermonRepository(s).metadata(revision).extra["video_readings"]
    assert spans == [{"label": "Romans 5:1-11", "start_ms": 240_123, "end_ms": 450_700}]
    assert len(_jobs(env, "render")) == 1


def test_video_preview_shows_newest_render(env: Env, tmp_path: Path) -> None:
    _login(env)
    store = LocalStore.for_data_dir(tmp_path / "data")
    with session_factory(env.engine).begin() as s:
        artifacts = ArtifactRepository(s)
        for content in (b"old render", b"new render!"):
            clip = tmp_path / f"{len(content)}.mp4"
            clip.write_bytes(content)
            ref = store.put(clip, mime="video/mp4")
            artifacts.add(
                env.service_id,
                "rendition",
                ref,
                storage_key=ref.sha256,
                meta={"name": "video_hq", "media_type": "video/mp4"},
            )
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert html.count("<video controls") == 1
    match = re.search(r'<video controls[^>]*src="/artifacts/(\d+)"', html)
    assert match is not None
    response = env.client.get(f"/artifacts/{match.group(1)}")
    assert response.content == b"new render!"


ARCHIVE_READINGS_DISABLED = {
    "outputs": [
        {
            "name": "archive",
            "type": "static_archive",
            "options": {"video_mode": "sermon_and_readings"},
        }
    ]
}
ARCHIVE_READINGS_ENABLED = {
    "outputs": [
        {
            "name": "archive",
            "type": "static_archive",
            "options": {
                "include_sermon_video": True,
                "video_mode": "sermon_and_readings",
            },
        }
    ]
}


@pytest.mark.parametrize("env", [ARCHIVE_READINGS_DISABLED], indirect=True)
def test_static_archive_video_disabled_hides_reading_spans(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Scripture reading spans" not in html


@pytest.mark.parametrize("env", [ARCHIVE_READINGS_ENABLED], indirect=True)
def test_static_archive_video_enabled_shows_reading_spans(env: Env) -> None:
    _login(env)
    html = env.client.get(f"/sermons/{env.sermon_id}").text
    assert "Scripture reading spans" in html


def test_htmx_save_returns_partial_without_reload(env: Env) -> None:
    _login(env)
    response = env.client.post(
        f"/sermons/{env.sermon_id}/revisions",
        data=_form(env, title="All Saints"),
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "<html" not in response.text
    assert "seek-audio" not in response.text
    assert "Saved revision 2." in response.text
    assert 'id="review-feedback"' in response.text
    assert 'id="publish-status"' in response.text
    assert 'name="revision_id" value="2"' in response.text
    assert 'id="revision-history"' in response.text
    assert "revision 2 by" in response.text
    assert 'name="base_revision_id" value="2"' in response.text
    with session_factory(env.engine)() as s:
        sermons = SermonRepository(s)
        revision = sermons.current_revision(env.sermon_id)
        assert revision is not None
        assert revision.number == 2
        assert sermons.metadata(revision).title == "All Saints"


def test_htmx_save_no_changes_and_invalid_boundaries(env: Env) -> None:
    _login(env)
    unchanged = env.client.post(
        f"/sermons/{env.sermon_id}/revisions",
        data=_form(env),
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )
    assert unchanged.status_code == 200
    assert "No changes to save." in unchanged.text

    invalid = env.client.post(
        f"/sermons/{env.sermon_id}/revisions",
        data=_form(env, sermon_end="0:10:00"),
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )
    assert invalid.status_code == 200
    assert "Times must be in order" in invalid.text
    assert "<html" not in invalid.text
    # errors refresh nothing but the feedback: swapping in fresh revision state while
    # the editor's fields still show the old revision would let a retry approve or
    # overwrite content the reviewer never saw
    assert 'id="publish-status"' not in invalid.text
    assert "base_revision_id" not in invalid.text
    with session_factory(env.engine)() as s:
        assert len(SermonRepository(s).revisions(env.sermon_id)) == 1
    assert env.queue.list() == []


def test_htmx_approve_returns_updated_publish_status(env: Env) -> None:
    _login(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/approve",
        data={"csrf_token": token, "revision_id": str(env.revision_id), "note": ""},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "<html" not in response.text
    assert "seek-audio" not in response.text
    assert "Approved revision 1." in response.text
    assert 'id="publish-status"' in response.text
    assert "Revision 1 is approved" in response.text
    assert 'hx-get="/sermons/1/publish-status" hx-trigger="every 3s"' in response.text
    with session_factory(env.engine)() as s:
        approval = SermonRepository(s).current_approval(env.sermon_id)
        assert approval is not None
    assert _jobs(env, "publish") == [
        {"sermon_id": env.sermon_id, "revision_id": env.revision_id, "approver": "rev"}
    ]


def test_htmx_publish_enqueues_and_polls(env: Env) -> None:
    _login(env)
    _approve(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/publish",
        data={"csrf_token": token},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "<html" not in response.text
    assert "Publish queued." in response.text
    assert 'hx-get="/sermons/1/publish-status" hx-trigger="every 3s"' in response.text
    assert _jobs(env, "publish") == [
        {"sermon_id": env.sermon_id, "revision_id": env.revision_id, "approver": "rev"}
    ]


def test_htmx_publish_without_approval_is_refused_inline(env: Env) -> None:
    _login(env)
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/publish",
        data={"csrf_token": token},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "Approve the current revision before publishing." in response.text
    assert 'id="publish-status"' not in response.text
    assert env.queue.list() == []


def test_htmx_stale_approve_does_not_refresh_the_revision_target(env: Env) -> None:
    _login(env)
    env.client.post(f"/sermons/{env.sermon_id}/revisions", data=_form(env, title="Newer"))
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    response = env.client.post(
        f"/sermons/{env.sermon_id}/approve",
        data={"csrf_token": token, "revision_id": str(env.revision_id)},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "A newer revision exists" in response.text
    assert 'id="publish-status"' not in response.text
    assert 'name="revision_id"' not in response.text
    assert env.queue.list() == []


def test_non_htmx_posts_still_redirect(env: Env) -> None:
    _login(env)
    save = env.client.post(
        f"/sermons/{env.sermon_id}/revisions",
        data=_form(env, title="All Saints"),
        follow_redirects=False,
    )
    assert save.status_code == 303

    invalid = env.client.post(
        f"/sermons/{env.sermon_id}/revisions",
        data=_form(env, sermon_end="0:10:00"),
        follow_redirects=False,
    )
    assert invalid.status_code == 400

    with session_factory(env.engine).begin() as s:
        revision = SermonRepository(s).current_revision(env.sermon_id)
        assert revision is not None
        revision_id = revision.id
    token = _csrf(env.client, f"/sermons/{env.sermon_id}")
    approve = env.client.post(
        f"/sermons/{env.sermon_id}/approve",
        data={"csrf_token": token, "revision_id": str(revision_id)},
        follow_redirects=False,
    )
    assert approve.status_code == 303
    publish = env.client.post(
        f"/sermons/{env.sermon_id}/publish",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert publish.status_code == 303
