# SPDX-License-Identifier: AGPL-3.0-only
import dataclasses
import os
import re
import time
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from docx_fixture import make_docx
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from test_local_run import PROPOSED, processors, tone

from georg.core.config import GeorgConfig, OutputConfig
from georg.core.errors import ModuleError, PublicationConflictError
from georg.core.types import (
    ArtifactRef,
    AudioSegment,
    BoundaryProposal,
    ExternalRef,
    PublicationRequest,
    ServiceBoundaries,
    Transcript,
)
from georg.db.engine import session_factory
from georg.db.models import Artifact
from georg.db.repositories import (
    ActivityRepository,
    ArtifactRepository,
    IdentityRepository,
    PublicationRepository,
    SermonRepository,
    ServiceRepository,
    UserRepository,
)
from georg.db.types import utcnow
from georg.jobs.queue import JobQueue
from georg.media.ffmpeg import probe
from georg.modules.processors.metadata import RulesMetadataGenerator
from georg.pipeline import Worker, discover, process_service, publish_sermon, render_revision
from georg.pipeline.retention import cleanup
from georg.pipeline.service import _bounds_key, _rendered_names, _renditions_for, publication_key
from georg.storage.local import LocalStore


@pytest.fixture
def config(tmp_path: Path) -> GeorgConfig:
    folder = tmp_path / "drive" / "SPX 11.01.26"
    folder.mkdir(parents=True)
    tone(folder / "1.wav", 5, 440)
    tone(folder / "2.wav", 7, 660)
    (folder / "2026-11-01_All_Saints__Day_-_DS1-Eric.docx").write_bytes(b"")
    old = time.time() - 3600
    for f in folder.iterdir():
        os.utime(f, (old, old))
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path / "data",
        "inputs": [{"name": "drive", "type": "local_folder",
                    "options": {"root": tmp_path / "drive", "folder_pattern": "SPX *"}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
    })  # fmt: skip


def test_discover_then_worker_proposes_a_revision(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    queue = JobQueue(engine)
    [service_id] = discover(config, sessions, queue)
    assert discover(config, sessions, queue) == []

    worker = Worker(config, engine, queue=queue, processors=processors(), worker_id="w")
    assert worker.run_once()
    assert not worker.run_once()
    assert queue.list()[0].status == "succeeded"

    with sessions() as s:
        [sermon] = SermonRepository(s).for_service(service_id)
        revision = SermonRepository(s).current_revision(sermon.id)
        assert revision is not None
        assert revision.author == "system"
        assert SermonRepository.boundaries(revision) == PROPOSED
        assert SermonRepository.metadata(revision).occasion == (
            "2026-11-01_All_Saints__Day_-_DS1-Eric.docx"
        )
        assert revision.transcript_markdown is not None
        assert "Grace to you." in revision.transcript_markdown
        kinds = sorted(a.kind for a in ArtifactRepository(s).for_service(service_id))
        assert kinds == ["boundary_proposal", *["rendition"] * 5,
                         "sermon_audio", "sermon_audio", "transcript_formatted"]  # fmt: skip
        cuts = cut_previews(s, service_id)
        assert sorted(cuts) == ["sermon_preview", "service_preview"]
        part_refs = [part.ref for part in ServiceRepository(s).get(service_id).parts]
        assert revision.source_part_refs == part_refs
        assert cuts["sermon_preview"].meta == {
            "name": "sermon_preview", "span": "sermon", "preview": True,
            "boundaries": [1_000, 4_000, 8_000, 11_000],
            "source_parts": part_refs,
        }  # fmt: skip
        assert abs((cuts["sermon_preview"].duration_ms or 0) - 4_000) < 200
        assert abs((cuts["service_preview"].duration_ms or 0) - 10_000) < 200
        info = probe(store_path(config, cuts["service_preview"]))
        assert (info.channels, info.sample_rate) == (1, 22050)
        [preview] = previews(s, service_id)
        assert preview.meta == {
            "name": "preview",
            "span": "recording",
            "source_parts": part_refs,
        }
        assert abs((preview.duration_ms or 0) - 12_000) < 200
        assert revision.sermon_audio_artifact_id is not None
        service = ServiceRepository(s).get(service_id)
        assert service.status_summary == "awaiting review"
        assert service.duration_ms is not None and service.duration_ms > 11_000

    # A retry after the proposal was saved changes nothing.
    assert process_service(config, sessions, service_id, processors()) is None


def test_rediscovery_preserves_part_exclusions(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    queue = JobQueue(engine)
    [service_id] = discover(config, sessions, queue)
    with sessions.begin() as s:
        service = ServiceRepository(s).get(service_id)
        ServiceRepository(s).set_part_included(service.parts[1].id, False)

    assert discover(config, sessions, queue) == []
    with sessions() as s:
        parts = ServiceRepository(s).get(service_id).parts
        assert [part.name for part in parts] == ["1.wav", "2.wav"]
        assert [part.included for part in parts] == [True, False]


def test_reprocess_adds_a_second_system_revision(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, first_id = processed(config, engine)
    with sessions.begin() as s:
        service_id = SermonRepository(s).get(sermon_id).service_id
        service = ServiceRepository(s).get(service_id)
        ServiceRepository(s).set_part_included(service.parts[1].id, False)

    class ShortDetector:
        version = "short-detector-1"

        def detect(
            self,
            segments: Sequence[AudioSegment],
            duration_ms: int,
            transcript: Transcript | None,
        ) -> BoundaryProposal:
            return BoundaryProposal(
                boundaries=ServiceBoundaries(
                    service_start_ms=500,
                    sermon_start_ms=1_000,
                    sermon_end_ms=4_000,
                    service_end_ms=4_800,
                ),
                confidence=0.9,
                explanation="short fake",
            )

    procs = dataclasses.replace(processors(), detector=ShortDetector())
    new_id = process_service(config, sessions, service_id, procs, reprocess=True)
    assert new_id is not None and new_id != first_id
    with sessions() as s:
        sermons = SermonRepository(s)
        [first, current] = sermons.revisions(sermon_id)
        assert current.id == new_id
        assert current.author == "system"
        assert current.number == 2
        assert current.parent_revision_id == first.id
        service = ServiceRepository(s).get(service_id)
        assert first.source_part_refs == [part.ref for part in service.parts]
        assert current.source_part_refs == [service.parts[0].ref]
        assert sermons.get(sermon_id).current_revision_id == new_id
        assert service.status_summary == "awaiting review"


def test_reprocess_is_refused_once_published(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, revision_id = processed(config, engine)
    with sessions.begin() as s:
        service_id = SermonRepository(s).get(sermon_id).service_id
        PublicationRepository(s).prepare(sermon_id, "website", revision_id, "georg:test:k")

    with pytest.raises(ModuleError, match="publication") as err:
        process_service(config, sessions, service_id, processors(), reprocess=True)
    assert not err.value.retryable


def test_worker_reruns_a_reprocess_job(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    queue = JobQueue(engine)
    [service_id] = discover(config, sessions, queue)
    worker = Worker(config, engine, queue=queue, processors=processors(), worker_id="w")
    assert worker.run_once()

    queue.enqueue("process", {"service_id": service_id, "reprocess": True})
    assert worker.run_once()
    with sessions() as s:
        [sermon] = SermonRepository(s).for_service(service_id)
        assert len(SermonRepository(s).revisions(sermon.id)) == 2


def test_discover_respects_configured_start_date(config: GeorgConfig, engine: Engine) -> None:
    from georg.core.config import DiscoveryConfig

    old_folder = config.inputs[0].options["root"] / "SPX 10.25.26"
    old_folder.mkdir()
    tone(old_folder / "1.wav", 5, 440)
    old = time.time() - 3600
    os.utime(old_folder / "1.wav", (old, old))
    config = config.model_copy(update={"discovery": DiscoveryConfig(start_date=date(2026, 11, 1))})
    sessions = session_factory(engine)

    # The configured floor applies on its own, and still clamps an earlier `since`.
    [service_id] = discover(config, sessions, JobQueue(engine))
    with sessions() as s:
        assert ServiceRepository(s).get(service_id).service_date == date(2026, 11, 1)
    assert discover(config, sessions, JobQueue(engine), since=datetime(2026, 10, 1)) == []
    assert discover(config, sessions, JobQueue(engine), since=datetime(2026, 11, 2)) == []


def test_failed_job_is_recorded(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    queue = JobQueue(engine)
    [service_id] = discover(config, sessions, queue)
    with sessions.begin() as s:
        ServiceRepository(s).get(service_id).hints = {"input": "gone"}
    worker = Worker(config, engine, queue=queue, processors=processors(), worker_id="w")
    assert worker.run_once()
    [job] = queue.list()
    assert job.status == "failed"
    assert job.last_error is not None and "gone" in job.last_error


def test_worker_releases_models_after_every_job(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    queue = JobQueue(engine)
    [service_id] = discover(config, sessions, queue)
    with sessions.begin() as s:
        ServiceRepository(s).get(service_id).hints = {"input": "gone"}
    procs = processors()
    released: list[str] = []
    for role in ("classifier", "transcriber", "metadata", "formatter"):
        getattr(procs, role).release = lambda role=role: released.append(role)
    worker = Worker(config, engine, queue=queue, processors=procs, worker_id="w")
    assert worker.run_once()
    assert queue.list()[0].status == "failed"
    assert released == ["classifier", "transcriber", "metadata", "formatter"]


class FakeOutput:
    def __init__(self, name: str, renditions: set[str], fail: Exception | None = None) -> None:
        self.name, self.renditions, self.fail = name, frozenset(renditions), fail
        self.wants_transcript = True
        self.requests: list[PublicationRequest] = []

    def find_existing(self, publication_key: str) -> ExternalRef | None:
        return None

    def publish(self, request: PublicationRequest) -> ExternalRef:
        self.requests.append(request)
        if self.fail:
            raise self.fail
        assert all(ref.path.is_file() for ref in request.files.values())
        return ExternalRef(target=self.name, external_id=f"id-{len(self.requests)}")


class CurrencyCheckingOutput(FakeOutput):
    def __init__(self, name: str, renditions: set[str]) -> None:
        super().__init__(name, renditions)
        self.current = True
        self.checked_keys: list[str] = []

    def publication_is_current(self, publication_key: str) -> bool:
        self.checked_keys.append(publication_key)
        return self.current


def processed(config: GeorgConfig, engine: Engine) -> tuple[int, int]:
    sessions = session_factory(engine)
    [service_id] = discover(config, sessions, JobQueue(engine))
    revision_id = process_service(config, sessions, service_id, processors())
    assert revision_id is not None
    with sessions() as s:
        [sermon] = SermonRepository(s).for_service(service_id)
        return sermon.id, revision_id


def previews(s: Session, service_id: int) -> list[Artifact]:
    return [a for a in ArtifactRepository(s).for_service(service_id)
            if a.meta.get("name") == "preview"]  # fmt: skip


def cut_previews(s: Session, service_id: int) -> dict[str, Artifact]:
    return {str(a.meta["name"]): a for a in ArtifactRepository(s).for_service(service_id)
            if a.meta.get("preview")}  # fmt: skip


def store_path(config: GeorgConfig, artifact: Artifact) -> Path:
    return LocalStore.for_data_dir(config.data_dir).path(artifact.sha256)


def test_reprocess_creates_a_missing_preview_once(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, _ = processed(config, engine)
    with sessions.begin() as s:
        service_id = SermonRepository(s).get(sermon_id).service_id
        [preview] = previews(s, service_id)
        s.delete(preview)  # as if processed before previews existed
    process_service(config, sessions, service_id, processors(), reprocess=True)
    process_service(config, sessions, service_id, processors(), reprocess=True)
    with sessions() as s:
        [preview] = previews(s, service_id)
        assert abs((preview.duration_ms or 0) - 12_000) < 200


def test_render_edited_boundaries(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, first = processed(config, engine)
    edited = PROPOSED.model_copy(update={"sermon_start_ms": 2_000})
    with sessions.begin() as s:
        repo = SermonRepository(s)
        old = repo.revision(first)
        revision_id = repo.add_revision(sermon_id, author="user:1", boundaries=edited,
                                        metadata=repo.metadata(old),
                                        transcript_markdown=old.transcript_markdown).id  # fmt: skip
    procs = processors()
    render_revision(config, sessions, revision_id, procs)
    assert procs.formatter.calls == 1  # type: ignore[union-attr]
    assert procs.transcriber.calls == 1  # type: ignore[attr-defined]
    with sessions() as s:
        revision = SermonRepository(s).current_revision(sermon_id)
        assert revision is not None and revision.id != revision_id
        audio = ArtifactRepository(s).get(revision.sermon_audio_artifact_id or 0)
        assert audio.meta["boundaries"] == [1_000, 2_000, 8_000, 11_000]
        assert abs((audio.duration_ms or 0) - 6_000) < 200
        count = len(ArtifactRepository(s).for_service(audio.service_id))
    render_revision(config, sessions, revision_id, procs)  # already rendered: no-op
    assert procs.transcriber.calls == 1  # type: ignore[attr-defined]
    with sessions() as s:
        assert len(ArtifactRepository(s).for_service(audio.service_id)) == count
        assert len(previews(s, audio.service_id)) == 1  # the preview is never re-cut
        cuts = [
            a
            for a in ArtifactRepository(s).for_service(audio.service_id)
            if a.meta.get("preview") and a.meta["boundaries"] == audio.meta["boundaries"]
        ]
        assert sorted(str(a.meta["name"]) for a in cuts) == ["sermon_preview", "service_preview"]
        sermon_cut = next(a for a in cuts if a.meta["name"] == "sermon_preview")
        assert abs((sermon_cut.duration_ms or 0) - 6_000) < 200


def test_additional_sermon_boundary_edit_retranscribes_independently(
    config: GeorgConfig, engine: Engine
) -> None:
    sessions = session_factory(engine)
    first_id, first_revision_id = processed(config, engine)
    edited = PROPOSED.model_copy(update={"sermon_start_ms": 2_000})
    with sessions.begin() as s:
        repo = SermonRepository(s)
        service_id = repo.get(first_id).service_id
        second = repo.create_additional(service_id, author="user:1")
        initial = repo.current_revision(second.id)
        assert initial is not None and initial.transcript_markdown is None
        revision_id = repo.add_revision(
            second.id,
            author="user:1",
            boundaries=edited,
            metadata=repo.metadata(initial),
            transcript_markdown=initial.transcript_markdown,
        ).id
        second_id = second.id

    procs = processors()
    render_revision(config, sessions, revision_id, procs)

    assert procs.formatter.calls == 1  # type: ignore[union-attr]
    assert procs.transcriber.calls == 1  # type: ignore[attr-defined]
    with sessions() as s:
        repo = SermonRepository(s)
        first = repo.revision(first_revision_id)
        current = repo.current_revision(second_id)
        assert current is not None and current.number == 3
        assert current.transcript_markdown is not None
        assert "Grace to you." in current.transcript_markdown
        assert repo.boundaries(current) == edited
        assert first.transcript_markdown is not None
        assert repo.get(first_id).current_revision_id == first.id


def test_additional_sermon_transcribes_even_when_audio_is_cached(
    config: GeorgConfig, engine: Engine
) -> None:
    sessions = session_factory(engine)
    first_id, first_revision_id = processed(config, engine)
    edited = PROPOSED.model_copy(update={"sermon_start_ms": 2_000})
    with sessions.begin() as s:
        repo = SermonRepository(s)
        old = repo.revision(first_revision_id)
        first_edit_id = repo.add_revision(
            first_id,
            author="user:1",
            boundaries=edited,
            metadata=repo.metadata(old),
            transcript_markdown=old.transcript_markdown,
        ).id
    render_revision(config, sessions, first_edit_id, processors())

    with sessions.begin() as s:
        repo = SermonRepository(s)
        service_id = repo.get(first_id).service_id
        second = repo.create_additional(service_id, author="user:1")
        initial = repo.current_revision(second.id)
        assert initial is not None and repo.boundaries(initial) == edited
        second_edit_id = repo.add_revision(
            second.id,
            author="user:1",
            boundaries=PROPOSED,
            metadata=repo.metadata(initial),
            transcript_markdown=initial.transcript_markdown,
        ).id
        second_id = second.id

    render_revision(config, sessions, second_edit_id, processors())

    with sessions() as s:
        current = SermonRepository(s).current_revision(second_id)
        assert current is not None and current.id != second_edit_id
        assert current.transcript_markdown is not None
        assert "Grace to you." in current.transcript_markdown
        assert SermonRepository(s).boundaries(current) == PROPOSED


def test_restore_with_existing_audio_keeps_its_transcript(
    config: GeorgConfig, engine: Engine
) -> None:
    sessions = session_factory(engine)
    sermon_id, initial_id = processed(config, engine)
    edited_transcript = "Edited transcript"
    moved = PROPOSED.model_copy(update={"sermon_start_ms": 2_000})
    with sessions.begin() as s:
        repo = SermonRepository(s)
        initial = repo.revision(initial_id)
        edited_id = repo.add_revision(
            sermon_id,
            author="user:1",
            boundaries=repo.boundaries(initial),
            metadata=repo.metadata(initial),
            transcript_markdown=edited_transcript,
            sermon_audio_artifact_id=initial.sermon_audio_artifact_id,
        ).id
        edited = repo.revision(edited_id)
        moved_id = repo.add_revision(
            sermon_id,
            author="user:1",
            boundaries=moved,
            metadata=repo.metadata(edited),
            transcript_markdown=edited.transcript_markdown,
        ).id
    render_revision(config, sessions, moved_id, processors())

    with sessions.begin() as s:
        repo = SermonRepository(s)
        rendered = repo.current_revision(sermon_id)
        assert rendered is not None and rendered.transcript_markdown != edited_transcript
        repo.add_revision(
            sermon_id,
            author="user:1",
            boundaries=repo.boundaries(rendered),
            metadata=repo.metadata(rendered),
            transcript_markdown=edited_transcript,
            sermon_audio_artifact_id=rendered.sermon_audio_artifact_id,
        )
        restored = repo.restore(edited_id, author="user:1")
        restored_id = restored.id

    procs = processors()
    render_revision(config, sessions, restored_id, procs)

    assert procs.transcriber.calls == 0  # type: ignore[attr-defined]
    assert procs.formatter.calls == 0  # type: ignore[union-attr]
    with sessions() as s:
        current = SermonRepository(s).current_revision(sermon_id)
        assert current is not None and current.id == restored_id
        assert current.transcript_markdown == edited_transcript


def test_render_adds_missing_cut_previews(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, revision_id = processed(config, engine)
    with sessions.begin() as s:
        service_id = SermonRepository(s).get(sermon_id).service_id
        service = ServiceRepository(s).get(service_id)
        ServiceRepository(s).set_part_included(service.parts[1].id, False)
        for artifact in cut_previews(s, service_id).values():
            s.delete(artifact)  # as if rendered before cut previews existed
    render_revision(config, sessions, revision_id, processors())
    with sessions() as s:
        cuts = cut_previews(s, service_id)
        assert sorted(cuts) == ["sermon_preview", "service_preview"]
        service = ServiceRepository(s).get(service_id)
        all_refs = [part.ref for part in service.parts]
        assert all(cut.meta["source_parts"] == all_refs for cut in cuts.values())


def test_publication_never_uses_cut_previews(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, revision_id = processed(config, engine)
    with sessions() as s:
        sermons = SermonRepository(s)
        service_id = sermons.get(sermon_id).service_id
        service = ServiceRepository(s).get(service_id)
        revision = sermons.revision(revision_id)
        boundaries = sermons.boundaries(revision)
        names = set(_renditions_for(s, service, boundaries, revision.source_part_refs))
    assert names == {"sermon", "service_hq", "service_phone", "sermon_phone"}


def test_equal_timestamp_cut_from_other_recording_parts_is_not_reused(
    config: GeorgConfig, engine: Engine
) -> None:
    sessions = session_factory(engine)
    sermon_id, revision_id = processed(config, engine)
    with sessions() as s:
        sermons = SermonRepository(s)
        service_id = sermons.get(sermon_id).service_id
        service = ServiceRepository(s).get(service_id)
        revision = sermons.revision(revision_id)
        boundaries = sermons.boundaries(revision)
        refs = list(revision.source_part_refs)
    assert len(refs) == 2

    def add_cut(sha256: str, parts: list[str]) -> None:
        with sessions.begin() as s:
            service = ServiceRepository(s).get(service_id)
            ArtifactRepository(s).add(
                service.id,
                "rendition",
                ArtifactRef(
                    path=Path("/unused"),
                    sha256=sha256,
                    size=1,
                    mime="audio/mpeg",
                    duration_ms=1,
                ),
                storage_key=sha256,
                meta={
                    "name": "equal_cut",
                    "boundaries": _bounds_key(boundaries),
                    "source_parts": parts,
                },
            )

    matching = "c" * 64
    add_cut("b" * 64, refs[:1])
    with sessions() as s:
        service = ServiceRepository(s).get(service_id)
        assert "equal_cut" not in _renditions_for(s, service, boundaries, refs)
        assert "equal_cut" not in _rendered_names(s, service, boundaries, refs)
    add_cut(matching, refs)
    with sessions() as s:
        service = ServiceRepository(s).get(service_id)
        assert _renditions_for(s, service, boundaries, refs)["equal_cut"].sha256 == matching
        assert "equal_cut" in _rendered_names(s, service, boundaries, refs)


def test_render_preserves_edited_metadata_and_replaces_unedited_transcript(
    config: GeorgConfig, engine: Engine
) -> None:
    sessions = session_factory(engine)
    sermon_id, first = processed(config, engine)
    edited = PROPOSED.model_copy(update={"sermon_end_ms": 9_000})
    with sessions.begin() as s:
        repo = SermonRepository(s)
        old = repo.revision(first)
        metadata = repo.metadata(old).model_copy(update={"title": "Reviewed title"})
        revision_id = repo.add_revision(
            sermon_id,
            author="user:1",
            boundaries=edited,
            metadata=metadata,
            transcript_markdown=old.transcript_markdown,
            field_origins={"metadata": "user"},
        ).id
    procs = processors()
    render_revision(config, sessions, revision_id, procs)
    assert procs.formatter.calls == 1  # type: ignore[union-attr]
    assert procs.transcriber.calls == 1  # type: ignore[attr-defined]
    with sessions() as s:
        current = SermonRepository(s).current_revision(sermon_id)
        assert current is not None and current.id != revision_id
        assert SermonRepository(s).metadata(current).title == "Reviewed title"
        assert current.field_origins["metadata"] == "user"
        assert current.transcript_markdown != old.transcript_markdown


def test_render_preserves_edited_transcript(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, first = processed(config, engine)
    edited = PROPOSED.model_copy(update={"sermon_end_ms": 9_000})
    transcript = "# My wording\n\nA reviewer-edited sentence.\n"
    with sessions.begin() as s:
        repo = SermonRepository(s)
        old = repo.revision(first)
        revision_id = repo.add_revision(
            sermon_id,
            author="user:1",
            boundaries=edited,
            metadata=repo.metadata(old),
            transcript_markdown=transcript,
            field_origins={"transcript": "user"},
        ).id
    procs = processors()
    render_revision(config, sessions, revision_id, procs)
    assert procs.formatter.calls == 0  # type: ignore[union-attr]
    assert procs.transcriber.calls == 0  # type: ignore[attr-defined]
    assert procs.metadata.calls == 0  # type: ignore[attr-defined]
    with sessions() as s:
        current = SermonRepository(s).current_revision(sermon_id)
        assert current is not None and current.id == revision_id
        assert current.transcript_markdown == transcript
        assert current.field_origins["transcript"] == "user"
        assert current.sermon_audio_artifact_id is not None


def test_render_service_only_boundary_change_keeps_revision(
    config: GeorgConfig, engine: Engine
) -> None:
    sessions = session_factory(engine)
    sermon_id, first = processed(config, engine)
    edited = PROPOSED.model_copy(update={"service_end_ms": 10_000})
    with sessions.begin() as s:
        repo = SermonRepository(s)
        old = repo.revision(first)
        revision_id = repo.add_revision(
            sermon_id,
            author="user:1",
            boundaries=edited,
            metadata=repo.metadata(old),
            transcript_markdown=old.transcript_markdown,
        ).id
    procs = processors()
    render_revision(config, sessions, revision_id, procs)
    assert procs.formatter.calls == 0  # type: ignore[union-attr]
    assert procs.transcriber.calls == 0  # type: ignore[attr-defined]
    assert procs.metadata.calls == 0  # type: ignore[attr-defined]
    with sessions() as s:
        current = SermonRepository(s).current_revision(sermon_id)
        assert current is not None and current.id == revision_id
        assert current.sermon_audio_artifact_id is not None


def test_publish_requires_approval_then_publishes_once(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, revision_id = processed(config, engine)
    good = FakeOutput("phone", {"service_phone"})
    with pytest.raises(ModuleError, match="not approved"):
        publish_sermon(config, sessions, sermon_id, outputs=[good])
    with sessions.begin() as s:
        user = UserRepository(s).add("rev", "x", "admin")
        SermonRepository(s).approve(revision_id, approved_by=user.id)

    bad = FakeOutput("website", {"sermon"}, fail=ModuleError("down", retryable=True))
    with pytest.raises(ModuleError, match="website: down") as err:
        publish_sermon(config, sessions, sermon_id, outputs=[good, bad], approver="Jane Reviewer")
    assert err.value.retryable
    [request] = good.requests
    with sessions() as s:
        church_id = IdentityRepository(s).church_id()
    assert request.publication_key == f"georg:{church_id}:sermon-{sermon_id}:phone"
    assert re.fullmatch(r"georg:[0-9a-f-]{36}:sermon-\d+:phone", request.publication_key)
    assert request.transcript_markdown is not None and request.service_date.day == 1
    assert request.approver == "Jane Reviewer"

    bad.fail = None
    statuses = publish_sermon(config, sessions, sermon_id, outputs=[good, bad])
    assert statuses == {"phone": "published", "website": "published"}
    assert len(good.requests) == 1  # not re-sent
    with sessions() as s:
        pubs = {p.target_name: p for p in PublicationRepository(s).for_sermon(sermon_id)}
        assert pubs["website"].status == "published"
        assert pubs["website"].external_id == "id-2"


def test_two_sermons_from_one_service_publish_with_distinct_keys(
    config: GeorgConfig, engine: Engine
) -> None:
    sessions = session_factory(engine)
    first_id, first_revision_id = processed(config, engine)
    with sessions.begin() as s:
        sermons = SermonRepository(s)
        service_id = sermons.get(first_id).service_id
        second = sermons.create_additional(service_id, author="user:1")
        user = UserRepository(s).add("rev", "x", "admin")
        sermons.approve(first_revision_id, approved_by=user.id)
        second_revision = sermons.current_revision(second.id)
        assert second_revision is not None
        sermons.approve(second_revision.id, approved_by=user.id)
        second_id = second.id

    output = FakeOutput("archive", {"sermon"})
    assert publish_sermon(config, sessions, first_id, outputs=[output]) == {"archive": "published"}
    assert publish_sermon(config, sessions, second_id, outputs=[output]) == {"archive": "published"}

    first_key, second_key = (request.publication_key for request in output.requests)
    assert first_key != second_key
    with sessions() as s:
        church_id = IdentityRepository(s).church_id()
        assert first_key == publication_key(church_id, first_id, "archive")
        assert second_key == publication_key(church_id, second_id, "archive")
        first_pubs = PublicationRepository(s).for_sermon(first_id)
        second_pubs = PublicationRepository(s).for_sermon(second_id)
        assert [p.publication_key for p in first_pubs] == [first_key]
        assert [p.publication_key for p in second_pubs] == [second_key]


def test_publish_uses_optional_output_currency_check(config: GeorgConfig, engine: Engine) -> None:
    config = config.model_copy(
        update={"review": config.review.model_copy(update={"require_approval": False})}
    )
    sessions = session_factory(engine)
    sermon_id, _revision_id = processed(config, engine)
    output = CurrencyCheckingOutput("archive", {"sermon"})

    assert publish_sermon(config, sessions, sermon_id, outputs=[output]) == {"archive": "published"}
    assert len(output.requests) == 1
    assert publish_sermon(config, sessions, sermon_id, outputs=[output]) == {"archive": "published"}
    assert len(output.requests) == 1
    assert output.checked_keys == [output.requests[0].publication_key]

    output.current = False
    assert publish_sermon(config, sessions, sermon_id, outputs=[output]) == {"archive": "published"}
    assert len(output.requests) == 2
    assert output.checked_keys == [output.requests[0].publication_key] * 2


def test_publish_skips_a_superseded_revision(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, first = processed(config, engine)
    with sessions.begin() as s:
        repo = SermonRepository(s)
        old = repo.revision(first)
        user = UserRepository(s).add("rev", "x", "admin")
        repo.approve(first, approved_by=user.id)
        repo.add_revision(
            sermon_id,
            author="user:1",
            boundaries=repo.boundaries(old),
            metadata=repo.metadata(old),
            transcript_markdown=old.transcript_markdown,
        )
    output = FakeOutput("website", {"sermon"})
    assert (
        publish_sermon(config, sessions, sermon_id, outputs=[output], expected_revision_id=first)
        == {}
    )
    assert output.requests == []


def test_publish_sends_previous_and_parks_conflicts(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, first = processed(config, engine)
    with sessions.begin() as s:
        user = UserRepository(s).add("rev", "x", "admin")
        SermonRepository(s).approve(first, approved_by=user.id)
    phone = FakeOutput("phone", {"service_phone"})
    website = FakeOutput("website", {"sermon"})
    publish_sermon(config, sessions, sermon_id, outputs=[phone, website])
    assert website.requests[0].previous is None
    with sessions() as s:
        found = PublicationRepository(s).find(sermon_id, "website")
        assert found is not None and found.published_at is not None
        written_at = found.published_at

    with sessions.begin() as s:
        repo = SermonRepository(s)
        old = repo.revision(first)
        second = repo.add_revision(
            sermon_id,
            author=f"user:{user.id}",
            boundaries=repo.boundaries(old),
            metadata=repo.metadata(old).model_copy(update={"title": "New title"}),
            transcript_markdown=old.transcript_markdown,
        ).id
        repo.approve(second, approved_by=user.id)
    website.fail = PublicationConflictError(
        "website: edited",
        fields=["title"],
        modified_by="Owner",
        modified_at=datetime(2026, 11, 13, tzinfo=UTC),
    )
    statuses = publish_sermon(config, sessions, sermon_id, outputs=[phone, website])
    assert statuses == {"phone": "published", "website": "conflict"}  # not raised: no retry
    sent = website.requests[-1]
    assert sent.metadata.title == "New title"
    assert sent.previous is not None and sent.previous.metadata.title != "New title"
    assert sent.existing is not None and sent.existing.written_at == written_at
    with sessions() as s:
        pub = PublicationRepository(s).find(sermon_id, "website")
        assert pub is not None and pub.status == "conflict"
        assert (pub.conflict_fields, pub.conflict_by) == (["title"], "Owner")
        assert pub.published_revision_id == first and pub.revision_id == second

    website.fail = None
    statuses = publish_sermon(
        config, sessions, sermon_id, outputs=[phone, website], only=["website"], skip=["title"]
    )
    assert statuses == {"website": "published"}
    assert website.requests[-1].skip == {"title"}
    assert website.requests[-1].previous is not None
    with sessions() as s:
        pub = PublicationRepository(s).find(sermon_id, "website")
        assert pub is not None and pub.status == "published"
        assert pub.published_revision_id == second and pub.conflict_fields is None
        assert pub.published_at is not None and pub.published_at > written_at


def test_publish_tolerates_a_purged_previous_rendition_file(
    config: GeorgConfig, engine: Engine
) -> None:
    sessions = session_factory(engine)
    sermon_id, first = processed(config, engine)
    with sessions.begin() as s:
        user_id = UserRepository(s).add("rev", "x", "admin").id
        SermonRepository(s).approve(first, approved_by=user_id)
    website = FakeOutput("website", {"sermon"})
    publish_sermon(config, sessions, sermon_id, outputs=[website])

    edited = PROPOSED.model_copy(update={"sermon_start_ms": 2_000})
    with sessions.begin() as s:
        repo = SermonRepository(s)
        old = repo.revision(first)
        second = repo.add_revision(
            sermon_id,
            author=f"user:{user_id}",
            boundaries=edited,
            metadata=repo.metadata(old),
            transcript_markdown="edited transcript",
        ).id
    render_revision(config, sessions, second, processors())
    with sessions.begin() as s:
        SermonRepository(s).approve(second, approved_by=user_id)
    with sessions() as s:
        repo = SermonRepository(s)
        old_audio = ArtifactRepository(s).get(repo.revision(first).sermon_audio_artifact_id or 0)
        current = repo.current_revision(sermon_id)
        assert current is not None
        new_audio = ArtifactRepository(s).get(current.sermon_audio_artifact_id or 0)
        assert old_audio.sha256 != new_audio.sha256
        old_path = store_path(config, old_audio)
    old_path.unlink()

    assert publish_sermon(config, sessions, sermon_id, outputs=[website]) == {
        "website": "published"
    }
    sent = website.requests[-1]
    assert sent.previous is not None
    assert sent.previous.files == {}


def test_publish_waits_for_missing_renditions(config: GeorgConfig, engine: Engine) -> None:
    config = config.model_copy(
        update={"review": config.review.model_copy(update={"require_approval": False})}
    )
    sermon_id, _ = processed(config, engine)
    with pytest.raises(ModuleError, match="not rendered yet") as err:
        publish_sermon(config, session_factory(engine), sermon_id,
                       outputs=[FakeOutput("x", {"nope"})])  # fmt: skip
    assert err.value.retryable


def test_publish_allows_optional_renditions_to_be_missing(
    config: GeorgConfig, engine: Engine
) -> None:
    config = config.model_copy(
        update={"review": config.review.model_copy(update={"require_approval": False})}
    )
    sermon_id, _ = processed(config, engine)
    output = FakeOutput("archive", {"sermon", "nope"})
    output.required_renditions = frozenset({"sermon"})

    assert publish_sermon(config, session_factory(engine), sermon_id, outputs=[output]) == {
        "archive": "published"
    }
    assert "nope" not in output.requests[0].files
    assert "sermon" in output.requests[0].files


def test_publish_builds_outputs_in_instance_timezone(
    config: GeorgConfig, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = config.model_copy(
        update={
            "timezone": "America/Chicago",
            "outputs": (OutputConfig(name="website", type="wordpress"),),
        }
    )
    sermon_id, _ = processed(config, engine)
    built: list[tuple[str, str]] = []

    def fake_build(
        c: OutputConfig, *, timezone: str = "UTC", resolver: object = None, data_dir: object = None
    ) -> FakeOutput:
        built.append((c.name, timezone))
        return FakeOutput(c.name, {"sermon"})

    monkeypatch.setattr("georg.pipeline.service.build_output", fake_build)
    with pytest.raises(ModuleError, match="not approved"):
        publish_sermon(config, session_factory(engine), sermon_id)
    assert built == [("website", "America/Chicago")]


def test_worker_queues_notice_when_reviewers_configured(
    config: GeorgConfig, engine: Engine
) -> None:
    review = config.review.model_copy(update={"notify": ("a@x.org",)})
    config = config.model_copy(update={"review": review})
    queue = JobQueue(engine)
    discover(config, session_factory(engine), queue)
    worker = Worker(config, engine, queue=queue, processors=processors())
    sent: list[dict[str, object]] = []
    worker.handlers["notify"] = sent.append
    assert worker.run_once() and worker.run_once()
    assert sent == [{"service_id": 1}]


def test_worker_reads_the_bulletin_for_metadata(
    config: GeorgConfig, engine: Engine, tmp_path: Path
) -> None:
    name = "2026-11-01_All_Saints__Day_-_DS1-Eric.docx"
    doc = make_docx(tmp_path / "drive" / "SPX 11.01.26" / name,
                    [["Feast of All Saints"], ["November 1, 2026"]])  # fmt: skip
    old = time.time() - 3600
    os.utime(doc, (old, old))
    sessions = session_factory(engine)
    queue = JobQueue(engine)
    [service_id] = discover(config, sessions, queue)
    metadata = RulesMetadataGenerator({"title": "Meditation for {occasion}"})
    procs = dataclasses.replace(processors(), metadata=metadata)
    assert Worker(config, engine, queue=queue, processors=procs, worker_id="w").run_once()
    with sessions() as s:
        [sermon] = SermonRepository(s).for_service(service_id)
        revision = SermonRepository(s).current_revision(sermon.id)
        assert revision is not None
        meta = SermonRepository.metadata(revision)
        assert meta.occasion == "Feast of All Saints"
        assert meta.title == "Meditation for Feast of All Saints"
        assert revision.field_origins["occasion"] == f"rules-4/document text: {name}"
        assert "boundaries" in revision.field_origins


def test_reprocess_after_purge_keeps_publications(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, revision_id = processed(config, engine)
    with sessions.begin() as s:
        service_id = SermonRepository(s).get(sermon_id).service_id
        ServiceRepository(s).get(service_id).purged_at = utcnow()
        pub = PublicationRepository(s).prepare(sermon_id, "website", revision_id, "georg:test:k")
        pub.external_id, pub_id = "8216", pub.id
    new_revision = process_service(config, sessions, service_id, processors(), reprocess=True)
    assert new_revision is not None and new_revision != revision_id
    with sessions() as s:
        assert ServiceRepository(s).get(service_id).purged_at is None
        (pub,) = PublicationRepository(s).for_sermon(sermon_id)
        assert pub.id == pub_id and pub.external_id == "8216"
        assert [x.id for x in SermonRepository(s).for_service(service_id)] == [sermon_id]


def test_reprocess_after_purge_restores_sibling_audio(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    first_id, first_revision_id = processed(config, engine)
    sibling_cut = PROPOSED.model_copy(update={"sermon_end_ms": 7_000})
    with sessions.begin() as s:
        repo = SermonRepository(s)
        service_id = repo.get(first_id).service_id
        second = repo.create_additional(service_id, author="user:1")
        initial = repo.current_revision(second.id)
        assert initial is not None
        second_edit_id = repo.add_revision(
            second.id,
            author="user:1",
            boundaries=sibling_cut,
            metadata=repo.metadata(initial),
            transcript_markdown=initial.transcript_markdown,
        ).id
        second_id = second.id
    render_revision(config, sessions, second_edit_id, processors())

    old_enough = utcnow() - timedelta(days=61)
    with sessions.begin() as s:
        repo = SermonRepository(s)
        publications = PublicationRepository(s)
        second_current = repo.current_revision(second_id)
        assert second_current is not None
        for sermon_id, revision_id in (
            (first_id, first_revision_id),
            (second_id, second_current.id),
        ):
            pub = publications.prepare(sermon_id, "website", revision_id, f"georg:test:{sermon_id}")
            pub.status = "published"
            pub.external_id = str(sermon_id)
            pub.published_at = old_enough
        service = ServiceRepository(s).get(service_id)
        service.discovered_at = old_enough

    queue = JobQueue(engine)
    for job in queue.list(status="queued"):
        queue.cancel(job.id)
    report = cleanup(config, sessions, queue, now=utcnow() + timedelta(days=1))
    assert [purge.service_id for purge in report.purges] == [service_id]
    with sessions() as s:
        assert ServiceRepository(s).get(service_id).purged_at is not None
        assert ArtifactRepository(s).for_service(service_id, "rendition") == []

    new_revision = process_service(config, sessions, service_id, processors(), reprocess=True)
    assert new_revision is not None

    store = LocalStore.for_data_dir(config.data_dir)
    with sessions() as s:
        repo = SermonRepository(s)
        current = repo.current_revision(second_id)
        assert current is not None and repo.boundaries(current) == sibling_cut
        sibling_renditions = [
            artifact
            for artifact in ArtifactRepository(s).for_service(service_id, "rendition")
            if artifact.meta.get("boundaries") == _bounds_key(sibling_cut)
        ]
        assert sibling_renditions
        assert all(
            store.location(artifact.storage_key).is_file() for artifact in sibling_renditions
        )
        assert ServiceRepository(s).get(service_id).purged_at is None


def _events(engine: Engine) -> list[tuple[str, str, str]]:
    with session_factory(engine)() as s:
        return [(e.kind, e.level, e.message) for e in ActivityRepository(s).recent(100)]


def test_activity_events_cover_discovery_processing_and_failures(
    config: GeorgConfig, engine: Engine
) -> None:
    sessions = session_factory(engine)
    queue = JobQueue(engine)
    [service_id] = discover(config, sessions, queue)
    worker = Worker(config, engine, queue=queue, processors=processors(), worker_id="w")
    assert worker.run_once()  # the process job
    events = _events(engine)
    assert any(
        kind == "discovery" and "Recording discovered" in message for kind, _, message in events
    )
    assert any(
        kind == "processing" and "Processing finished" in message for kind, _, message in events
    )
    assert not worker.run_once()

    # A discovery check records what it found (or did not).
    queue.enqueue("discover", {})
    while worker.run_once():
        pass
    events = _events(engine)
    assert any(
        kind == "discovery" and "Checked for new recordings" in message
        for kind, _, message in events
    )

    # A failing job records an error event, a retrying one an info event.
    with sessions.begin() as s:
        ServiceRepository(s).get(service_id).hints = {"input": "gone"}
    queue.enqueue("process", {"service_id": service_id, "reprocess": True}, max_attempts=1)
    while worker.run_once():
        pass
    events = _events(engine)
    assert any(
        kind == "jobs" and level == "error" and "failed" in message
        for kind, level, message in events
    )


def test_publish_records_activity_events(config: GeorgConfig, engine: Engine) -> None:
    sessions = session_factory(engine)
    sermon_id, revision_id = processed(config, engine)
    with sessions.begin() as s:
        user = UserRepository(s).add("rev", "x", "admin")
        SermonRepository(s).approve(revision_id, approved_by=user.id)
    bad = FakeOutput("website", {"sermon"}, fail=ModuleError("down", retryable=True))
    with pytest.raises(ModuleError):
        publish_sermon(config, sessions, sermon_id, outputs=[bad], approver="Jane Reviewer")
    events = _events(engine)
    assert any(
        kind == "publish" and level == "error" and "Publish to website failed" in message
        for kind, level, message in events
    )
    bad.fail = None
    publish_sermon(config, sessions, sermon_id, outputs=[bad], approver="Jane Reviewer")
    conflict = FakeOutput(
        "copy",
        {"sermon"},
        fail=PublicationConflictError("edited", fields=["title"]),
    )
    publish_sermon(config, sessions, sermon_id, outputs=[conflict], approver="Jane Reviewer")
    events = _events(engine)
    assert any(
        kind == "publish" and level == "info" and message == "Published to website"
        for kind, level, message in events
    )
    with sessions() as s:
        publish_events = [
            event for event in ActivityRepository(s).recent(100) if event.kind == "publish"
        ]
    assert len(publish_events) == 3
    assert all(event.detail.get("approver") == "Jane Reviewer" for event in publish_events)
