# SPDX-License-Identifier: AGPL-3.0-only
"""Discovery and processing of services recorded in the database."""

import copy
import hashlib
import json
import logging
import mimetypes
import shutil
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from georg.core.assets import resolve_output_asset_options
from georg.core.config import GeorgConfig, NamedModuleConfig, OutputConfig
from georg.core.contracts import (
    DocumentInputSource,
    ExplainingMetadataGenerator,
    InputSource,
    MediaInputSource,
    OutputTarget,
)
from georg.core.errors import ConfigError, ModuleError, PublicationConflictError
from georg.core.types import (
    ArtifactRef,
    ExternalRef,
    MediaInput,
    PublicationRequest,
    RemoteMedia,
    SermonMetadata,
    ServiceBoundaries,
    SourceItem,
    SourcePart,
)
from georg.db.marq_store import MarqRepository
from georg.db.models import Artifact, Service
from georg.db.module_store import make_secret_resolver, output_config_version
from georg.db.repositories import (
    ActivityRepository,
    ArtifactRepository,
    IdentityRepository,
    ModuleConfigRepository,
    PublicationRepository,
    SermonRepository,
    ServiceRepository,
)
from georg.documents import extract_text, is_supported
from georg.jobs.queue import JobQueue
from georg.marq.client import MarqClient
from georg.marq.matcher import match_bulletin_project
from georg.media import ffmpeg
from georg.media.video import (
    MP4_MIME,
    VIDEO_ENGINE_VERSION,
    MissingSourceVideoError,
    VideoEncodingProfile,
    VideoMode,
    VideoReadingSpan,
    render_video,
)
from georg.pipeline.local import (
    CUT_PREVIEWS,
    PREVIEW,
    LocalRunResult,
    StageCache,
    cut_preview_sources,
    run_local,
)
from georg.pipeline.registry import Processors, build_input, build_output
from georg.storage.base import ArtifactNotFoundError
from georg.storage.local import LocalStore

if TYPE_CHECKING:
    from georg.modules.outputs.static_archive.importing import HttpHead
    from georg.modules.outputs.static_archive.output import StaticArchiveOutput
    from georg.pipeline.topics import TopicBackfillResult, TopicChatClient

log = logging.getLogger(__name__)


def _require_active(session: Session) -> None:
    """Discovery and publishing stop on a paused (imported) or frozen (exported)
    instance, so two deployments never act on the same church."""
    state = IdentityRepository(session).state()
    if state == "frozen":
        raise ModuleError(
            "this instance was exported and is frozen; it never publishes again",
            retryable=False,
        )
    if state == "paused":
        raise ModuleError(
            "this instance is paused after import; run `georg resume` first",
            retryable=False,
        )


INPUT_HINT = "input"
DISCOVER_STAMP_MIN_AGE: Final = timedelta(minutes=10)
"""Minimum interval between `last_worked_at` writes from periodic input discovery."""


def _stamp_worked(
    sessions: sessionmaker[Session],
    version_id: int | None,
    *,
    min_age: timedelta | None = None,
) -> None:
    if version_id is None:
        return
    with sessions.begin() as session:
        ModuleConfigRepository(session).stamp_worked(version_id, min_age=min_age)


"""`Service.hints` key naming the configured input that discovered it."""
PROCESS = "process"
DISCOVER = "discover"
RENDER = "render"
PUBLISH = "publish"
REBUILD_OUTPUT = "rebuild_output"
"""Lightweight output-maintenance job kind (ADR 0006 §7): regenerates an output's
public shell from its own published state, without re-uploading unchanged media."""

IMPORT_LEGACY = "import_legacy_sermons"
"""Legacy sermon import job kind (ADR 0007 §3.3): writes schema-v2 external-audio
publication states for verified legacy sermons and triggers one archive rebuild."""


@dataclass(frozen=True)
class _BulletinDocument:
    """A service's selected bulletin PDF before it is copied into the artifact store."""

    path: Path
    name: str
    source: str


def discover(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    queue: JobQueue,
    *,
    since: datetime | None = None,
) -> list[int]:
    """Record new recordings from every input and queue them; return their service IDs."""
    with sessions() as session:
        _require_active(session)
    floor = config.discovery.start_date
    if floor is not None and (since is None or since.date() < floor):
        since = datetime(floor.year, floor.month, floor.day, tzinfo=UTC)
    new_ids = []
    resolver = make_secret_resolver(sessions)
    for input_config in config.inputs:
        source = build_input(input_config, resolver=resolver)
        for item in source.discover(since):
            item = item.model_copy(update={"hints": {**item.hints, INPUT_HINT: input_config.name}})
            with sessions.begin() as session:
                service, new = ServiceRepository(session).add_discovered(item)
                service_id = service.id
                if new:
                    ActivityRepository(session).record(
                        "discovery",
                        f"Recording discovered: {item.title or item.source_ref}",
                        service_id=service_id,
                        detail={"input": input_config.name, "source_ref": item.source_ref},
                    )
            if new:
                queue.enqueue(PROCESS, {"service_id": service_id})
                new_ids.append(service_id)
                log.info("discovered service %d: %s", service_id, item.title or item.source_ref)
        _stamp_worked(sessions, input_config.version_id, min_age=DISCOVER_STAMP_MIN_AGE)
    return new_ids


def _input_config(config: GeorgConfig, name: object) -> NamedModuleConfig:
    for input_config in config.inputs:
        if input_config.name == name:
            return input_config
    raise ModuleError(f"no configured input named {name!r}")


def process_service(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    service_id: int,
    processors: Processors,
    *,
    store: LocalStore | None = None,
    cache: StageCache | None = None,
    reprocess: bool = False,
) -> int | None:
    """Fetch, analyse and render a service, then propose a new sermon revision.

    Returns the new revision's ID, or None if the sermon already has revisions
    (e.g. a retry after the proposal was saved), in which case nothing changes.
    With `reprocess`, an already-processed service runs again: the proposal is
    added as a new `system` revision (the previous proposal stays restorable),
    unless the sermon already has a publication record, which is refused.
    """
    store = store or LocalStore.for_data_dir(config.data_dir)
    cache = cache or StageCache(config.data_dir / "cache")
    with sessions() as session:
        repo = ServiceRepository(session)
        service = repo.get(service_id)
        item = repo.to_source_item(service)
        included = tuple(
            part for part, row in zip(item.parts, service.parts, strict=True) if row.included
        )
        source_part_refs = [part.ref for part in included]
        input_name = service.hints.get(INPUT_HINT)
        was_purged = service.purged_at is not None
        existing = SermonRepository(session).for_service(service_id)
        has_revisions = any(sermon.current_revision_id for sermon in existing)
        if has_revisions and not reprocess:
            return None
        if reprocess:
            publications = PublicationRepository(session)
            published = any(publications.for_sermon(sermon.id) for sermon in existing)
            if published and service.purged_at is None:
                raise ModuleError(f"service {service_id} has a publication; refusing to reprocess")
    if not included:
        raise ModuleError(f"service {service_id} has no included recording parts")

    result, out_dir, used, bulletin, parts = _run(
        config, sessions, service_id, item, included, input_name, processors, cache
    )
    video_files, video_meta = _render_video_files(
        config,
        sessions,
        service_id,
        parts,
        result.boundaries,
        result.metadata,
        cache,
        source_part_refs,
    )
    with sessions.begin() as session:
        sermon_audio_id = _store_files(
            session,
            store,
            config,
            service_id,
            result,
            out_dir,
            source_part_refs,
            transcript=True,
            bulletin=bulletin,
            refresh_bulletin=True,
            video_files=video_files,
            video_meta=video_meta,
        )
        _record_run(session, service_id, cache.root, used)
        sermons = SermonRepository(session)
        found = sermons.for_service(service_id)
        sermon = found[0] if found else sermons.create(service_id)
        revision = sermons.add_revision(
            sermon.id,
            author="system",
            boundaries=result.boundaries,
            metadata=result.metadata,
            transcript_markdown=result.files["transcript"].read_text(encoding="utf-8"),
            field_origins={"boundaries": processors.detector.version, **result.metadata_origins},
            sermon_audio_artifact_id=sermon_audio_id,
            source_part_refs=source_part_refs,
        )
        service = ServiceRepository(session).get(service_id)
        service.duration_ms = result.duration_ms
        service.status_summary = "awaiting review"
        revision_id = revision.id
        ActivityRepository(session).record(
            "processing",
            f"Processing finished for {service.title or service.source_ref}; ready for review",
            service_id=service_id,
            detail={"revision_id": revision_id},
        )
    shutil.rmtree(out_dir, ignore_errors=True)
    log.info("service %d: proposed revision %d (%s)", service_id, revision_id, result.timings)
    if reprocess and was_purged:
        with sessions() as session:
            sermons = SermonRepository(session)
            sibling_revision_ids = [
                sibling_revision.id
                for sibling in sermons.for_service(service_id)[1:]
                if (sibling_revision := sermons.current_revision(sibling.id)) is not None
            ]
        for sibling_revision_id in sibling_revision_ids:
            render_revision(
                config, sessions, sibling_revision_id, processors, store=store, cache=cache
            )
    return revision_id


def render_revision(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    revision_id: int,
    processors: Processors,
    *,
    store: LocalStore | None = None,
    cache: StageCache | None = None,
) -> None:
    """Render a reviewer-edited revision while preserving editorial changes."""
    store = store or LocalStore.for_data_dir(config.data_dir)
    cache = cache or StageCache(config.data_dir / "cache")
    with sessions() as session:
        sermons = SermonRepository(session)
        revision = sermons.revision(revision_id)
        boundaries = sermons.boundaries(revision)
        metadata = sermons.metadata(revision)
        parent = (
            sermons.revision(revision.parent_revision_id)
            if revision.parent_revision_id is not None
            else None
        )
        replace_transcript = (
            parent is not None
            and revision.sermon_audio_artifact_id is None
            and (
                boundaries.sermon_start_ms != parent.sermon_start_ms
                or boundaries.sermon_end_ms != parent.sermon_end_ms
            )
            and revision.transcript_markdown == parent.transcript_markdown
        )
        service_id = sermons.get(revision.sermon_id).service_id
        source_part_refs = list(revision.source_part_refs)
        repo = ServiceRepository(session)
        service = repo.get(service_id)
        expected = {spec.name for spec in config.renditions}
        expected |= cut_preview_sources(config.renditions).keys()
        already_rendered = any(
            candidate.number > revision.number
            and candidate.author == "system"
            and sermons.boundaries(candidate) == boundaries
            for candidate in sermons.revisions(revision.sermon_id)
        )
        audio_rendered = expected <= _rendered_names(session, service, boundaries, source_part_refs)
        video_requirements = _video_requirements_for_render(
            config, boundaries, metadata, source_part_refs
        )
        rendered_videos = (
            _rendered_video_cache_keys(session, service, source_part_refs)
            if video_requirements
            else {}
        )
        video_pending = any(
            requirement.renderable
            and requirement.cache_key not in rendered_videos.get(requirement.rendition, {})
            for requirement in video_requirements
        )
        if (already_rendered or not replace_transcript) and audio_rendered and not video_pending:
            return
        item = repo.to_source_item(service)
        included = _parts_for_refs(item, source_part_refs)
        input_name = service.hints.get(INPUT_HINT)
    result, out_dir, used, _bulletin, parts = _run(
        config,
        sessions,
        service_id,
        item,
        included,
        input_name,
        processors,
        cache,
        boundaries=boundaries,
        metadata_override=metadata,
        transcribe_sermon=replace_transcript,
        format_transcript=replace_transcript,
    )
    video_files, video_meta = _render_video_files(
        config,
        sessions,
        service_id,
        parts,
        result.boundaries,
        result.metadata,
        cache,
        source_part_refs,
    )
    with sessions.begin() as session:
        sermon_audio_id = _store_files(
            session,
            store,
            config,
            service_id,
            result,
            out_dir,
            source_part_refs,
            transcript=replace_transcript,
            video_files=video_files,
            video_meta=video_meta,
        )
        _record_run(session, service_id, cache.root, used)
        sermons = SermonRepository(session)
        current = sermons.revision(revision_id)
        if replace_transcript:
            transcript_markdown = result.files["transcript"].read_text(encoding="utf-8")
            field_origins = dict(current.field_origins)
            field_origins["transcript"] = (
                processors.sermon_transcriber or processors.transcriber
            ).version
            rendered = sermons.add_revision(
                current.sermon_id,
                author="system",
                boundaries=result.boundaries,
                metadata=sermons.metadata(current),
                transcript_markdown=transcript_markdown,
                field_origins=field_origins,
                sermon_audio_artifact_id=sermon_audio_id,
                source_part_refs=source_part_refs,
            )
            log.info(
                "revision %d: rendered as revision %d (%s)",
                revision_id,
                rendered.id,
                result.timings,
            )
        elif sermon_audio_id and current.sermon_audio_artifact_id is None:
            sermons.attach_sermon_audio(revision_id, sermon_audio_id)
        ActivityRepository(session).record(
            "processing",
            "Audio re-rendered after edits",
            service_id=service_id,
            detail={"revision_id": revision_id},
        )
    shutil.rmtree(out_dir, ignore_errors=True)
    if not replace_transcript:
        log.info("revision %d: rendered (%s)", revision_id, result.timings)


def _fetch_service_media(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    service_id: int,
    item: SourceItem,
    included: tuple[SourcePart, ...],
    input_name: object,
    dest_dir: Path,
) -> tuple[Sequence[MediaInput], InputSource, SourceItem]:
    if not included:
        raise ModuleError(f"service {service_id} has no included recording parts")
    item = item.model_copy(update={"parts": included})
    input_cfg = _input_config(config, input_name)
    source = build_input(input_cfg, resolver=make_secret_resolver(sessions))
    if isinstance(source, MediaInputSource):
        parts: Sequence[MediaInput] = source.fetch_media(item, dest_dir)
    else:
        parts = source.fetch(item, dest_dir)
    _stamp_worked(sessions, input_cfg.version_id)
    return parts, source, item


def fetch_service_media(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    service_id: int,
    item: SourceItem,
    included: tuple[SourcePart, ...],
    input_name: object,
    dest_dir: Path,
) -> Sequence[MediaInput]:
    """Fetch one service's selected parts through its configured input.

    Inputs implementing `MediaInputSource` may return streamable remote media instead
    of filling disk; older inputs use their ordinary local fetch contract.
    """
    parts, _source, _item = _fetch_service_media(
        config, sessions, service_id, item, included, input_name, dest_dir
    )
    return parts


def _run(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    service_id: int,
    item: SourceItem,
    included: tuple[SourcePart, ...],
    input_name: object,
    processors: Processors,
    cache: StageCache,
    *,
    boundaries: ServiceBoundaries | None = None,
    metadata_override: SermonMetadata | None = None,
    transcribe_sermon: bool = True,
    format_transcript: bool = True,
) -> tuple[LocalRunResult, Path, set[Path], _BulletinDocument | None, Sequence[MediaInput]]:
    work = config.data_dir / "work" / str(service_id)
    parts, source, item = _fetch_service_media(
        config, sessions, service_id, item, included, input_name, work / "parts"
    )
    out_dir = work / "out"
    shutil.rmtree(out_dir, ignore_errors=True)
    document_texts: Mapping[str, str] = {}
    document_paths: dict[str, Path] = {}
    bulletin: _BulletinDocument | None = None
    generator = processors.metadata
    uses_documents = isinstance(generator, ExplainingMetadataGenerator) and generator.uses_documents
    if metadata_override is None:
        document_paths = _document_paths(
            source, item, cache.root / "documents", pdf_only=not uses_documents
        )
        marq_bulletin = _fetch_marq_bulletin(sessions, item, work / "documents")
        if marq_bulletin is not None:
            bulletin = _BulletinDocument(marq_bulletin, marq_bulletin.name, "marq")
        else:
            bulletin = _companion_bulletin(document_paths)
    if metadata_override is None and uses_documents:
        document_texts = {
            name: text
            for name, path in document_paths.items()
            if (text := extract_text(path, name))
        }
    if bulletin is not None and bulletin.source == "marq":
        text = extract_text(bulletin.path, bulletin.name)
        if text:
            document_texts = {**document_texts, bulletin.name: text}
    run_cache = copy.copy(cache)
    run_cache.used = set()
    result = run_local(
        parts,
        out_dir,
        processors,
        cache=run_cache,
        renditions=config.renditions,
        language=config.language,
        source=item,
        document_texts=document_texts,
        boundaries=boundaries,
        metadata_override=metadata_override,
        transcribe_sermon=transcribe_sermon,
        format_transcript=format_transcript,
    )
    return result, out_dir, run_cache.used, bulletin, parts


def _project_id(project: Mapping[str, object]) -> str | None:
    for key in ("id", "projectId", "project_id"):
        value = project.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, int):
            return str(value)
    return None


def _fetch_marq_bulletin(
    sessions: sessionmaker[Session], item: SourceItem, dest_dir: Path
) -> Path | None:
    """Best-effort Marq bulletin export; every failure only logs a warning."""
    if item.service_date is None:
        return None
    try:
        with sessions() as session:
            settings = MarqRepository(session).load()
        if not settings.enabled:
            return None
        if not settings.configured or not settings.authorized:
            log.warning(
                "service %s: Marq bulletin import is enabled but not configured and authorized",
                item.source_ref,
            )
            return None
        assert settings.client_id is not None
        assert settings.client_secret is not None
        assert settings.access_token is not None
        assert settings.refresh_token is not None

        def persist(
            access_token: str,
            refresh_token: str,
            expires_at: datetime | None,
            expected_refresh_token: str,
        ) -> None:
            with sessions.begin() as session:
                MarqRepository(session).save_tokens(
                    access_token=access_token,
                    refresh_token=refresh_token,
                    expires_at=expires_at,
                    expected_refresh_token=expected_refresh_token,
                )

        with MarqClient(
            client_id=settings.client_id,
            client_secret=settings.client_secret,
            access_token=settings.access_token,
            refresh_token=settings.refresh_token,
            expires_at=settings.expires_at,
            persist_tokens=persist,
        ) as client:
            projects = client.list_projects(parent=settings.folder_id)
            project = match_bulletin_project(projects, item.service_date, item.title)
            if project is None:
                log.warning(
                    "service %s: no Marq bulletin project matches %s",
                    item.source_ref,
                    item.service_date.isoformat(),
                )
                return None
            project_id = _project_id(project)
            if project_id is None:
                log.warning("service %s: matching Marq project has no id", item.source_ref)
                return None
            return client.export_pdf(project_id, dest_dir / "marq-bulletin.pdf", dpi=settings.dpi)
    except Exception as exc:
        # Marq evidence is always optional: malformed API data, token persistence
        # failures, and client bugs must not turn into audio-processing failures.
        log.warning("service %s: Marq bulletin unavailable: %s", item.source_ref, exc)
        return None


def _document_paths(
    source: InputSource, item: SourceItem, dest_dir: Path, *, pdf_only: bool = False
) -> dict[str, Path]:
    """Local copies of the item's readable companion documents; problems are only logged."""
    names = item.hints.get("documents") or []
    if not isinstance(source, DocumentInputSource):
        if names:
            log.info(
                "input %s cannot fetch documents", getattr(source, "name", type(source).__name__)
            )
        return {}
    paths: dict[str, Path] = {}
    for name in names if isinstance(names, list | tuple) else []:
        if not isinstance(name, str):
            continue
        if pdf_only and not name.lower().endswith(".pdf"):
            continue
        if not is_supported(name):
            log.info("skipping document %r: only .docx, .pdf, and .txt are read", name)
            continue
        try:
            path = source.fetch_document(item, name, dest_dir)
        except Exception as exc:
            log.warning("could not fetch document %r: %s", name, exc)
            continue
        if path is None:
            log.warning("document %r is no longer in the service folder", name)
            continue
        paths[name] = path
    return paths


def _companion_bulletin(document_paths: Mapping[str, Path]) -> _BulletinDocument | None:
    """The first companion PDF, treated as the service bulletin when Marq has none."""
    for name in sorted(document_paths):
        if name.lower().endswith(".pdf"):
            return _BulletinDocument(document_paths[name], name, "companion_document")
    return None


def _bounds_key(b: ServiceBoundaries) -> list[int]:
    return [b.service_start_ms, b.sermon_start_ms, b.sermon_end_ms, b.service_end_ms]


def _parts_for_refs(item: SourceItem, refs: Sequence[str]) -> tuple[SourcePart, ...]:
    by_ref = {part.ref: part for part in item.parts}
    missing = [ref for ref in refs if ref not in by_ref]
    if missing:
        raise ModuleError(f"recording parts are no longer available: {', '.join(missing)}")
    return tuple(by_ref[ref] for ref in refs)


class _VideoOutputOptions(BaseModel):
    """The rendering subset of a video output's options; publishing secrets stay unused."""

    model_config = ConfigDict(extra="ignore")

    video_mode: VideoMode = "sermon_and_readings"
    video_rendition: str = Field(default="sermon_video", min_length=1)
    intro_path: str = ""
    outro_path: str = ""
    video_bitrate_kbps: int = Field(default=3300, gt=0)
    video_width: int = Field(default=1920, gt=0, multiple_of=2)
    video_height: int = Field(default=1080, gt=0, multiple_of=2)
    draw_overlay_badges: bool = True
    transition_fade_ms: int = Field(default=500, ge=0)


@dataclass(frozen=True)
class _VideoRequirement:
    output_name: str
    rendition: str
    mode: VideoMode
    readings: tuple[VideoReadingSpan, ...]
    readings_payload: tuple[dict[str, object], ...]
    intro_path: Path | None
    outro_path: Path | None
    intro_asset: str | None
    outro_asset: str | None
    profile: VideoEncodingProfile
    cache_key: str

    @property
    def renderable(self) -> bool:
        return self.mode == "sermon_only" or bool(self.readings)


def _is_video_output(output: OutputConfig) -> bool:
    if output.type == "static_archive":
        return output.options.get("include_sermon_video") is True
    return output.type == "youtube" or "video_mode" in output.options


def video_rendition_names(outputs: Iterable[OutputConfig]) -> set[str]:
    """Rendition names produced by the configured video outputs."""
    names: set[str] = set()
    for output in outputs:
        if not _is_video_output(output):
            continue
        default_rendition = "archive_video" if output.type == "static_archive" else "sermon_video"
        rendition = output.options.get("video_rendition", default_rendition)
        if isinstance(rendition, str) and rendition:
            names.add(rendition)
    return names


def _parse_video_options(
    output: OutputConfig, options: Mapping[str, object]
) -> _VideoOutputOptions | None:
    if not _is_video_output(output):
        return None
    values = dict(options)
    if output.type == "static_archive":
        values.setdefault("video_mode", "sermon_only")
        values.setdefault("video_rendition", "archive_video")
        values.setdefault("video_bitrate_kbps", 1000)
        values.setdefault("video_width", 1280)
        values.setdefault("video_height", 720)
        values.setdefault("transition_fade_ms", 1000)
    try:
        return _VideoOutputOptions.model_validate(values)
    except ValidationError as exc:
        raise ConfigError(f"output {output.name!r}: invalid video options: {exc}") from exc


def _video_readings(
    metadata: SermonMetadata, output_name: str, *, overlay_badges: bool
) -> tuple[VideoReadingSpan, ...]:
    raw = metadata.extra.get("video_readings") or []
    if not isinstance(raw, list):
        raise ModuleError(
            f"output {output_name!r}: video_readings metadata must be a list", retryable=False
        )
    spans: list[VideoReadingSpan] = []
    for item in raw:
        try:
            span = VideoReadingSpan.model_validate(item)
        except ValidationError as exc:
            raise ModuleError(
                f"output {output_name!r}: invalid video reading span: {exc}", retryable=False
            ) from exc
        if overlay_badges and span.overlay_text is None:
            span = span.model_copy(update={"overlay_text": span.label})
        spans.append(span)
    return tuple(sorted(spans, key=lambda span: (span.start_ms, span.end_ms, span.label)))


def _asset_identity(
    path: Path | None, asset_ref: str | None, output_name: str, label: str
) -> str | None:
    if asset_ref:
        return asset_ref
    if path is None:
        return None
    if not path.is_file():
        raise ConfigError(f"output {output_name!r}: {label} {path} does not exist")
    return f"sha256:{ffmpeg.sha256_file(path)}"


def _video_cache_key(
    *,
    mode: VideoMode,
    rendition: str,
    boundaries: ServiceBoundaries,
    source_part_refs: Sequence[str],
    readings_payload: Sequence[Mapping[str, object]],
    intro_identity: str | None,
    outro_identity: str | None,
    profile: VideoEncodingProfile,
) -> str:
    payload = {
        "cache_version": 1,
        "engine": VIDEO_ENGINE_VERSION,
        "mode": mode,
        "rendition": rendition,
        "boundaries": _bounds_key(boundaries),
        "source_parts": list(source_part_refs),
        "readings": list(readings_payload),
        "intro": intro_identity,
        "outro": outro_identity,
        "profile": profile.model_dump(mode="json"),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _video_requirements(
    config: GeorgConfig,
    boundaries: ServiceBoundaries,
    metadata: SermonMetadata,
    source_part_refs: Sequence[str],
) -> list[_VideoRequirement]:
    """The video renditions configured outputs need at these boundaries and metadata."""
    requirements: list[_VideoRequirement] = []
    for output in config.outputs:
        raw = dict(output.options)
        if not _is_video_output(output):
            continue
        try:
            resolved = (
                resolve_output_asset_options(raw, config.data_dir)
                if any(key.endswith("_asset") for key in raw)
                else raw
            )
        except ConfigError as exc:
            raise ConfigError(f"output {output.name!r}: {exc}") from exc
        options = _parse_video_options(output, resolved)
        if options is None:
            continue
        readings = _video_readings(
            metadata, output.name, overlay_badges=options.draw_overlay_badges
        )
        readings_payload = tuple(
            dict(span.model_dump(mode="json", exclude_none=True)) for span in readings
        )
        intro_path = Path(options.intro_path) if options.intro_path else None
        outro_path = Path(options.outro_path) if options.outro_path else None
        intro_asset = str(raw.get("intro_asset") or "") or None
        outro_asset = str(raw.get("outro_asset") or "") or None
        profile = VideoEncodingProfile(
            width=options.video_width,
            height=options.video_height,
            fps=30,
            video_bitrate_kbps=options.video_bitrate_kbps,
            audio_bitrate_kbps=128,
            draw_overlay_badges=options.draw_overlay_badges,
            transition_fade_ms=options.transition_fade_ms,
        )
        cache_key = _video_cache_key(
            mode=options.video_mode,
            rendition=options.video_rendition,
            boundaries=boundaries,
            source_part_refs=source_part_refs,
            readings_payload=readings_payload,
            intro_identity=_asset_identity(intro_path, intro_asset, output.name, "intro_path"),
            outro_identity=_asset_identity(outro_path, outro_asset, output.name, "outro_path"),
            profile=profile,
        )
        requirements.append(
            _VideoRequirement(
                output_name=output.name,
                rendition=options.video_rendition,
                mode=options.video_mode,
                readings=readings,
                readings_payload=readings_payload,
                intro_path=intro_path,
                outro_path=outro_path,
                intro_asset=intro_asset or (str(intro_path) if intro_path else None),
                outro_asset=outro_asset or (str(outro_path) if outro_path else None),
                profile=profile,
                cache_key=cache_key,
            )
        )
    by_rendition: dict[str, set[str]] = {}
    outputs_by_rendition: dict[str, list[str]] = {}
    for requirement in requirements:
        by_rendition.setdefault(requirement.rendition, set()).add(requirement.cache_key)
        outputs_by_rendition.setdefault(requirement.rendition, []).append(requirement.output_name)
    conflicts = [name for name, keys in by_rendition.items() if len(keys) > 1]
    if conflicts:
        name = sorted(conflicts)[0]
        outputs = ", ".join(sorted(outputs_by_rendition[name]))
        raise ConfigError(
            f"outputs {outputs} render the same video rendition {name!r} differently; "
            "give them distinct video_rendition names or identical video settings"
        )
    return requirements


def _video_requirements_for_render(
    config: GeorgConfig,
    boundaries: ServiceBoundaries,
    metadata: SermonMetadata,
    source_part_refs: Sequence[str],
) -> tuple[_VideoRequirement, ...]:
    """Video requirements for a processing pass, without blocking audio on bad settings."""
    try:
        return tuple(_video_requirements(config, boundaries, metadata, source_part_refs))
    except ConfigError as exc:
        log.warning("skipping video renditions: %s", exc)
        return ()


def _rendered_video_cache_keys(
    session: Session, service: Service, source_part_refs: Sequence[str]
) -> dict[str, dict[str, set[str]]]:
    """Catalogued video media fingerprints, by rendition and settings cache key."""
    legacy_refs = [part.ref for part in service.parts]
    rendered: dict[str, dict[str, set[str]]] = {}
    for artifact in ArtifactRepository(session).for_service(service.id):
        if artifact.kind != "rendition":
            continue
        is_video = artifact.mime == MP4_MIME or artifact.meta.get("media_type") == MP4_MIME
        key = artifact.meta.get("video_cache_key")
        media_key = artifact.meta.get("video_media_key")
        name = artifact.meta.get("name")
        if (
            is_video
            and isinstance(key, str)
            and isinstance(media_key, str)
            and isinstance(name, str)
            and artifact_matches_source_parts(artifact, source_part_refs, legacy_refs)
        ):
            rendered.setdefault(name, {}).setdefault(key, set()).add(media_key)
    return rendered


def _media_source_cache_key(parts: Sequence[MediaInput]) -> str:
    stats: list[object] = []
    for part in parts:
        if isinstance(part, RemoteMedia):
            stats.extend(("remote", part.key))
        else:
            stat = part.stat()
            stats.extend(("local", str(part.resolve()), stat.st_size, stat.st_mtime_ns))
    return StageCache.key("video-source-1", *stats)


def _render_video_files(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    service_id: int,
    parts: Sequence[MediaInput],
    boundaries: ServiceBoundaries,
    metadata: SermonMetadata,
    cache: StageCache,
    source_part_refs: Sequence[str],
) -> tuple[dict[str, Path], dict[str, dict[str, object]]]:
    """Render or reuse configured video renditions, returning files and artifact metadata."""
    requirements = list(
        _video_requirements_for_render(config, boundaries, metadata, source_part_refs)
    )
    if not requirements:
        return {}, {}
    renderable: list[_VideoRequirement] = []
    for requirement in requirements:
        if requirement.renderable:
            renderable.append(requirement)
        else:
            log.warning(
                "service %d: output %s needs sermon_and_readings video, but no Scripture "
                "reading spans are marked; skipping video rendition %s until review is saved",
                service_id,
                requirement.output_name,
                requirement.rendition,
            )
    if not renderable:
        return {}, {}
    with sessions() as session:
        service = ServiceRepository(session).get(service_id)
        already = _rendered_video_cache_keys(session, service, source_part_refs)
    media_key = _media_source_cache_key(parts)
    files: dict[str, Path] = {}
    metadata_by_name: dict[str, dict[str, object]] = {}
    for requirement in renderable:
        if requirement.rendition in files:
            continue
        if media_key in already.get(requirement.rendition, {}).get(requirement.cache_key, set()):
            continue
        cache_key = StageCache.key(requirement.cache_key, media_key)
        video_path = cache.path("video", cache_key, ".mp4")
        sidecar = video_path.with_name(f"{video_path.name}.json")
        cache.used.add(sidecar)

        def produce(
            req: _VideoRequirement = requirement,
            path: Path = video_path,
            side: Path = sidecar,
        ) -> dict[str, object] | None:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                rendered = render_video(
                    parts,
                    req.mode,
                    boundaries,
                    path,
                    readings=req.readings,
                    intro=req.intro_path,
                    outro=req.outro_path,
                    profile=req.profile,
                )
            except (MissingSourceVideoError, ffmpeg.AudioTimelineDurationUnknownError) as exc:
                log.warning(
                    "service %d: output %s cannot render video rendition %s: %s",
                    service_id,
                    req.output_name,
                    req.rendition,
                    exc,
                )
                return None
            payload: dict[str, object] = {
                "duration_ms": rendered.duration_ms,
                "chapters": [
                    {"start_ms": chapter.start_ms, "title": chapter.title}
                    for chapter in rendered.chapters
                ],
            }
            tmp = side.with_name(f".{side.name}.partial")
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            tmp.replace(side)
            return payload

        payload: dict[str, object] | None = None
        if video_path.is_file() and sidecar.is_file():
            try:
                loaded = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
            if (
                isinstance(loaded, dict)
                and isinstance(loaded.get("duration_ms"), int)
                and isinstance(loaded.get("chapters"), list)
            ):
                payload = loaded
        if payload is None:
            payload = produce()
        if payload is None:
            continue
        files[requirement.rendition] = video_path
        metadata_by_name[requirement.rendition] = {
            "media_type": MP4_MIME,
            "boundaries": _bounds_key(boundaries),
            "source_parts": list(source_part_refs),
            "video_mode": requirement.mode,
            "video_readings": [dict(span) for span in requirement.readings_payload],
            "intro_asset": requirement.intro_asset,
            "outro_asset": requirement.outro_asset,
            "video_chapters": payload["chapters"],
            "video_cache_key": requirement.cache_key,
            "video_media_key": media_key,
            "video_profile": requirement.profile.model_dump(mode="json"),
            "duration_ms": payload["duration_ms"],
        }
    return files, metadata_by_name


def artifact_matches_source_parts(
    artifact: Artifact, source_part_refs: Sequence[str], legacy_part_refs: Sequence[str]
) -> bool:
    """Whether a stored artifact was cut from the same ordered recording parts.

    Artifacts stored before this metadata existed are accepted only for a revision
    using every known part, the single selection those deployments could produce.
    """
    stored = artifact.meta.get("source_parts")
    if stored is None:
        return list(source_part_refs) == list(legacy_part_refs)
    return isinstance(stored, list) and stored == list(source_part_refs)


def _catalog_bulletin(
    session: Session, store: LocalStore, service_id: int, bulletin: _BulletinDocument
) -> Artifact | None:
    """Copy a bulletin PDF into the artifact store and catalogue it once per digest."""
    artifacts = ArtifactRepository(session)
    try:
        ref = store.put(bulletin.path, mime="application/pdf")
    except OSError as exc:
        log.warning("service %d: bulletin PDF %r unavailable: %s", service_id, bulletin.name, exc)
        return None
    existing = artifacts.for_service(service_id, "bulletin_pdf")
    if existing and existing[-1].sha256 == ref.sha256:
        return existing[-1]
    return artifacts.add(
        service_id,
        "bulletin_pdf",
        ref,
        storage_key=ref.sha256,
        meta={"name": bulletin.name, "source": bulletin.source},
    )


def _store_files(
    session: Session,
    store: LocalStore,
    config: GeorgConfig,
    service_id: int,
    result: LocalRunResult,
    out_dir: Path,
    source_part_refs: Sequence[str],
    *,
    transcript: bool = True,
    bulletin: _BulletinDocument | None = None,
    refresh_bulletin: bool = False,
    video_files: Mapping[str, Path] | None = None,
    video_meta: Mapping[str, Mapping[str, object]] | None = None,
) -> int | None:
    """Store a run's files as artifacts; return the sermon audio's artifact ID."""
    if refresh_bulletin:
        if bulletin is not None:
            _catalog_bulletin(session, store, service_id, bulletin)
        else:
            artifacts = ArtifactRepository(session)
            for artifact in artifacts.for_service(service_id, "bulletin_pdf"):
                session.delete(artifact)
    spans = {spec.name: spec.span for spec in config.renditions}
    preview_spans = {name: span for span, name in CUT_PREVIEWS.items()}
    files = [(n, p) for n, p in result.files.items() if transcript or n != "transcript"]
    files.extend((video_files or {}).items())
    if transcript:
        files.append(("report", out_dir / "report.json"))
    video_details = video_meta or {}
    video_paths = set((video_files or {}).values())
    artifacts = ArtifactRepository(session)
    legacy_refs = [part.ref for part in ServiceRepository(session).get(service_id).parts]
    previews = {
        a.sha256
        for a in artifacts.for_service(service_id)
        if _is_preview(a) and artifact_matches_source_parts(a, source_part_refs, legacy_refs)
    }
    sermon_audio_id = None
    for name, path in files:
        ref = store.put(path, mime=mimetypes.guess_type(path.name)[0] or "application/json")
        meta: dict[str, object] = {"name": name, "source_parts": list(source_part_refs)}
        if name == PREVIEW:
            if ref.sha256 in previews:
                continue
            kind = "rendition"
            ref = ref.model_copy(update={"duration_ms": ffmpeg.probe(path).duration_ms})
            meta["span"] = "recording"
        elif name in preview_spans:
            kind = "rendition"
            ref = ref.model_copy(update={"duration_ms": ffmpeg.probe(path).duration_ms})
            meta.update(span=preview_spans[name], preview=True)
            meta["boundaries"] = _bounds_key(result.boundaries)
        elif name in video_details and path in video_paths:
            kind = "rendition"
            details = dict(video_details[name])
            duration_ms = details.pop("duration_ms", None)
            ref = ref.model_copy(
                update={"duration_ms": duration_ms if isinstance(duration_ms, int) else None}
            )
            meta.update(details)
        elif name == "transcript":
            kind = "transcript_formatted" if result.formatted else "transcript_raw"
        elif name == "report":
            kind = "boundary_proposal"
        else:
            kind = "sermon_audio" if spans.get(name) == "sermon" else "rendition"
            ref = ref.model_copy(update={"duration_ms": ffmpeg.probe(path).duration_ms})
            meta["boundaries"] = _bounds_key(result.boundaries)
        artifact = artifacts.add(service_id, kind, ref, storage_key=ref.sha256, meta=meta)
        if kind == "sermon_audio" and (sermon_audio_id is None or name == "sermon"):
            sermon_audio_id = artifact.id
    return sermon_audio_id


def _record_run(session: Session, service_id: int, cache_root: Path, used: set[Path]) -> None:
    """Remember the cache files the run relied on; the service has files again."""
    service = ServiceRepository(session).get(service_id)
    entries = {str(path.relative_to(cache_root)) for path in used if path.is_file()}
    service.cache_entries = sorted(set(service.cache_entries) | entries)
    service.purged_at = None


def _is_preview(artifact: Artifact) -> bool:
    return artifact.kind == "rendition" and artifact.meta.get("name") == PREVIEW


def _rendered_names(
    session: Session,
    service: Service,
    boundaries: ServiceBoundaries,
    source_part_refs: Sequence[str],
) -> set[str]:
    """Names of everything already cut at these boundaries from the same parts."""
    key = _bounds_key(boundaries)
    legacy_refs = [part.ref for part in service.parts]
    return {
        str(a.meta.get("name"))
        for a in ArtifactRepository(session).for_service(service.id)
        if a.kind in ("rendition", "sermon_audio")
        and a.mime != MP4_MIME
        and a.meta.get("media_type") != MP4_MIME
        and a.meta.get("boundaries") == key
        and artifact_matches_source_parts(a, source_part_refs, legacy_refs)
    }


def _rendition_artifacts(
    session: Session,
    service: Service,
    boundaries: ServiceBoundaries,
    source_part_refs: Sequence[str],
    video_cache_keys: Mapping[str, Collection[str]] | None = None,
) -> tuple[dict[str, Artifact], dict[str, Artifact]]:
    """Newest audio and video renditions at these boundaries, each keyed by name."""
    key = _bounds_key(boundaries)
    legacy_refs = [part.ref for part in service.parts]
    audio: dict[str, Artifact] = {}
    video: dict[str, Artifact] = {}
    for artifact in ArtifactRepository(session).for_service(service.id):
        if (
            artifact.kind in ("rendition", "sermon_audio")
            and artifact.meta.get("boundaries") == key
            and artifact_matches_source_parts(artifact, source_part_refs, legacy_refs)
            and not artifact.meta.get("preview")
        ):
            name = str(artifact.meta.get("name"))
            video_key = artifact.meta.get("video_cache_key")
            is_video = artifact.mime == MP4_MIME or artifact.meta.get("media_type") == MP4_MIME
            if (
                video_cache_keys is not None
                and is_video
                and (
                    not isinstance(video_key, str)
                    or video_key not in video_cache_keys.get(name, set())
                )
            ):
                continue
            found = video if is_video else audio
            if name not in found or artifact.id > found[name].id:
                found[name] = artifact
    return audio, video


def _renditions_for(
    session: Session,
    service: Service,
    boundaries: ServiceBoundaries,
    source_part_refs: Sequence[str],
    video_cache_keys: Mapping[str, Collection[str]] | None = None,
) -> dict[str, Artifact]:
    """The newest stored rendition of each name, with audio winning name collisions.

    Cut previews are left out: outputs never publish them.
    """
    audio, video = _rendition_artifacts(
        session, service, boundaries, source_part_refs, video_cache_keys
    )
    return {**video, **audio}


def publication_key(church_id: str, sermon_id: int, target_name: str) -> str:
    """The sermon's idempotency key at a target, namespaced by the church's UUID.

    The UUID is permanent, so the key survives renaming the `instance` slug;
    keys made before the UUID existed are migrated once, never recomputed.
    """
    return f"georg:{church_id}:sermon-{sermon_id}:{target_name}"


@dataclass(frozen=True)
class _Content:
    """What a revision publishes: metadata, date, transcript and stored files."""

    metadata: SermonMetadata
    service_id: int
    service_date: date | None
    transcript: str | None
    files: dict[str, ArtifactRef]
    audio_rendition_names: frozenset[str]
    video_files: dict[str, ArtifactRef]
    video_output_renditions: dict[str, str]
    bulletin: ArtifactRef | None
    video_chapters: dict[str, list[dict[str, object]]]


def _content(
    session: Session,
    store: LocalStore,
    revision_id: int,
    config: GeorgConfig,
    *,
    missing_ok: bool = False,
) -> _Content:
    sermons = SermonRepository(session)
    revision = sermons.revision(revision_id)
    metadata = sermons.metadata(revision)
    service = ServiceRepository(session).get(sermons.get(revision.sermon_id).service_id)
    boundaries = sermons.boundaries(revision)
    requirements = _video_requirements(config, boundaries, metadata, revision.source_part_refs)
    video_keys: dict[str, set[str]] = {}
    for requirement in requirements:
        video_keys.setdefault(requirement.rendition, set()).add(requirement.cache_key)
    audio_renditions, video_renditions = _rendition_artifacts(
        session,
        service,
        boundaries,
        revision.source_part_refs,
        video_cache_keys=video_keys,
    )

    def stored_refs(candidates: Mapping[str, Artifact]) -> dict[str, ArtifactRef]:
        refs: dict[str, ArtifactRef] = {}
        for name, artifact in candidates.items():
            try:
                path = store.path(artifact.sha256)
            except ArtifactNotFoundError:
                if not missing_ok:
                    raise
                continue
            refs[name] = ArtifactRef(
                path=path,
                sha256=artifact.sha256,
                size=artifact.size,
                mime=artifact.mime,
                duration_ms=artifact.duration_ms,
            )
        return refs

    files = stored_refs(audio_renditions)
    video_files = stored_refs(video_renditions)
    video_chapters: dict[str, list[dict[str, object]]] = {}
    for name, artifact in video_renditions.items():
        if name not in video_files:
            continue
        chapters = artifact.meta.get("video_chapters")
        if isinstance(chapters, list):
            video_chapters[name] = [dict(c) for c in chapters if isinstance(c, dict)]
    bulletin_ref = None
    bulletins = ArtifactRepository(session).for_service(service.id, "bulletin_pdf")
    if bulletins:
        artifact = bulletins[-1]
        try:
            path = store.path(artifact.sha256)
        except ArtifactNotFoundError:
            log.warning(
                "service %d: catalogued bulletin PDF %s is missing; publishing without it",
                service.id,
                artifact.sha256,
            )
        else:
            bulletin_ref = ArtifactRef(
                path=path,
                sha256=artifact.sha256,
                size=artifact.size,
                mime=artifact.mime,
            )
    return _Content(
        metadata=metadata,
        service_id=service.id,
        service_date=metadata.service_date or service.service_date,
        transcript=revision.transcript_markdown,
        files=files,
        audio_rendition_names=frozenset(spec.name for spec in config.renditions),
        video_files=video_files,
        video_output_renditions={
            requirement.output_name: requirement.rendition for requirement in requirements
        },
        bulletin=bulletin_ref,
        video_chapters=video_chapters,
    )


def _files_for_target(content: _Content, target: OutputTarget) -> dict[str, ArtifactRef]:
    """Rendition files for one output, resolving audio/video name collisions by type."""
    video_rendition = content.video_output_renditions.get(target.name)
    files: dict[str, ArtifactRef] = {}
    for name in target.renditions:
        if name == video_rendition:
            if name in content.video_files:
                files[name] = content.video_files[name]
        elif name in content.files:
            files[name] = content.files[name]
        elif name in content.video_files and name not in content.audio_rendition_names:
            files[name] = content.video_files[name]
    return files


def _request(
    content: _Content,
    target: OutputTarget,
    key: str,
    *,
    existing: ExternalRef | None = None,
    approver: str | None = None,
    previous: _Content | None = None,
    skip: Collection[str] = (),
    overwrite: Collection[str] = (),
) -> PublicationRequest:
    assert content.service_date is not None
    files = _files_for_target(content, target)
    if content.bulletin is not None:
        if "bulletin_pdf" in files:
            log.warning(
                "service %d: rendition name 'bulletin_pdf' collides with the bulletin artifact; "
                "output %s receives the rendition",
                content.service_id,
                target.name,
            )
        else:
            files["bulletin_pdf"] = content.bulletin
    chapters = next(
        (
            content.video_chapters[name]
            for name, artifact in files.items()
            if artifact.mime == MP4_MIME and content.video_chapters.get(name)
        ),
        None,
    )
    metadata = content.metadata
    if chapters:
        metadata = metadata.model_copy(
            update={"extra": {**metadata.extra, "video_chapters": chapters}}
        )
    return PublicationRequest(
        publication_key=key,
        service_date=content.service_date,
        metadata=metadata,
        transcript_markdown=content.transcript if target.wants_transcript else None,
        files=files,
        existing=existing,
        approver=approver,
        previous=None
        if previous is None
        else _request(
            replace(previous, service_date=previous.service_date or content.service_date),
            target,
            key,
        ),
        skip=frozenset(skip),
        overwrite=frozenset(overwrite),
    )


def pending_request(
    config: GeorgConfig,
    session: Session,
    sermon_id: int,
    target: OutputTarget,
    *,
    store: LocalStore | None = None,
) -> PublicationRequest | None:
    """The request publishing the sermon's current revision to `target` would send, with
    what the target last accepted as `previous`; None without a revision or date."""
    store = store or LocalStore.for_data_dir(config.data_dir)
    sermons = SermonRepository(session)
    revision = sermons.current_revision(sermon_id)
    if revision is None:
        return None
    content = _content(session, store, revision.id, config)
    if content.service_date is None:
        return None
    publication = PublicationRepository(session).find(sermon_id, target.name)
    previous = (
        _content(session, store, publication.published_revision_id, config, missing_ok=True)
        if publication and publication.published_revision_id
        else None
    )
    key = (
        publication.publication_key
        if publication
        else publication_key(IdentityRepository(session).church_id(), sermon_id, target.name)
    )
    return _request(content, target, key, previous=previous)


def publish_sermon(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    sermon_id: int,
    *,
    store: LocalStore | None = None,
    outputs: Sequence[OutputTarget] | None = None,
    only: Collection[str] | None = None,
    skip: Collection[str] = (),
    overwrite: Collection[str] = (),
    approver: str | None = None,
    expected_revision_id: int | None = None,
) -> dict[str, str]:
    """Publish the sermon's current revision to every output (or those named in `only`);
    return status by output.

    Outputs already holding this revision are skipped. Each output is sent what it last
    accepted, so it can send only what changed; `skip` and `overwrite` name output fields
    a reviewer decided to leave alone or to overwrite after an edit at the target.
    `approver` names the person who approved or started this publish. Jobs carry
    `expected_revision_id`; when a newer revision has superseded it, publishing is a
    successful no-op so the newer revision's own job can publish it under its approver.
    Each output is attempted even if another fails; any failure is raised afterwards so the
    job is retried, except a `PublicationConflictError`, which waits for a reviewer.
    """
    store = store or LocalStore.for_data_dir(config.data_dir)
    resolver = make_secret_resolver(sessions)
    version_ids = {c.name: c.version_id for c in config.outputs}
    targets = (
        list(outputs)
        if outputs is not None
        else [
            build_output(c, timezone=config.timezone, resolver=resolver, data_dir=config.data_dir)
            for c in config.outputs
        ]
    )
    if only is not None:
        targets = [t for t in targets if t.name in only]
    with sessions() as session:
        sermons = SermonRepository(session)
        revision = sermons.current_revision(sermon_id)
        if revision is None:
            raise ModuleError(f"sermon {sermon_id} has no revision")
        if expected_revision_id is not None and revision.id != expected_revision_id:
            log.info(
                "sermon %d: publish of revision %d skipped; current revision is %d",
                sermon_id,
                expected_revision_id,
                revision.id,
            )
            return {}
        if config.review.require_approval and not sermons.is_approved(sermon_id):
            raise ModuleError(f"sermon {sermon_id}'s current revision is not approved")
        revision_id = revision.id
        _require_active(session)
        if ServiceRepository(session).get(sermons.get(sermon_id).service_id).purged_at:
            raise ModuleError(
                f"sermon {sermon_id}: its files were removed by retention cleanup; "
                "reprocess the service first",
                retryable=False,
            )
        video_output_names = {output.name for output in config.outputs if _is_video_output(output)}
        video_config_error: ConfigError | None = None
        content_config = config
        try:
            content = _content(session, store, revision_id, config)
        except ConfigError as exc:
            video_config_error = exc
            content_config = config.model_copy(
                update={
                    "outputs": tuple(
                        output for output in config.outputs if output.name not in video_output_names
                    )
                }
            )
            content = _content(session, store, revision_id, content_config)
        church_id = IdentityRepository(session).church_id()
    if content.service_date is None:
        raise ModuleError(f"sermon {sermon_id} has no service date")

    video_options: dict[str, _VideoOutputOptions] = {}
    for output in config.outputs:
        if not _is_video_output(output):
            continue
        try:
            options = _parse_video_options(output, output.options)
        except ConfigError:
            continue
        if options is not None:
            video_options[output.name] = options
    statuses: dict[str, str] = {}
    errors: list[ModuleError] = []
    actor_detail = {"approver": approver} if approver else {}
    for target in targets:
        if target.name in video_output_names and video_config_error is not None:
            errors.append(ModuleError(f"{target.name}: {video_config_error}", retryable=False))
            statuses[target.name] = "failed"
            continue
        required_renditions = getattr(target, "required_renditions", target.renditions)
        missing = required_renditions - _files_for_target(content, target).keys()
        if missing:
            video = video_options.get(target.name)
            if (
                video is not None
                and video.video_mode == "sermon_and_readings"
                and video.video_rendition in missing
                and not content.metadata.extra.get("video_readings")
            ):
                errors.append(
                    ModuleError(
                        f"{target.name}: video rendition {video.video_rendition!r} was not "
                        "rendered because no Scripture reading spans are marked; open the "
                        "review page, add the Scripture reading spans, save, wait for "
                        "rendering to finish, and then publish to YouTube",
                        retryable=False,
                    )
                )
            else:
                errors.append(
                    ModuleError(
                        f"{target.name}: not rendered yet: {sorted(missing)}", retryable=True
                    )
                )
            statuses[target.name] = "waiting"
            continue
        key = publication_key(church_id, sermon_id, target.name)
        with sessions() as session:
            pubs = PublicationRepository(session)
            found = pubs.find(sermon_id, target.name)
            previous = (
                _content(
                    session,
                    store,
                    found.published_revision_id,
                    content_config,
                    missing_ok=True,
                )
                if found and found.published_revision_id
                else None
            )
        if found and found.status == "published" and found.revision_id == revision_id:
            current = True
            currency_check = getattr(target, "publication_is_current", None)
            if callable(currency_check):
                try:
                    current = bool(currency_check(found.publication_key))
                except Exception as exc:
                    current = False
                    log.warning(
                        "sermon %d: %s publication currency check failed; republishing: %s",
                        sermon_id,
                        target.name,
                        exc,
                    )
            if current:
                statuses[target.name] = "published"
                continue
        with sessions.begin() as session:
            pubs = PublicationRepository(session)
            publication = pubs.prepare(sermon_id, target.name, revision_id, key)
            publication_id = publication.id
            key = publication.publication_key
            existing = pubs.external_ref(publication)
            pubs.mark_publishing(publication_id)
        try:
            existing = existing or target.find_existing(key)
            ref = target.publish(
                _request(
                    content,
                    target,
                    key,
                    existing=existing,
                    approver=approver,
                    previous=previous,
                    skip=skip,
                    overwrite=overwrite,
                )
            )
        except PublicationConflictError as exc:
            statuses[target.name] = "conflict"
            with sessions.begin() as session:
                PublicationRepository(session).mark_conflict(
                    publication_id,
                    str(exc),
                    fields=exc.fields,
                    by=exc.modified_by,
                    at=exc.modified_at,
                )
                ActivityRepository(session).record(
                    "publish",
                    f"Publish to {target.name} paused: the website was edited; needs a decision",
                    service_id=content.service_id,
                    detail={
                        "sermon_id": sermon_id,
                        "target": target.name,
                        "error": str(exc),
                        **actor_detail,
                    },
                )
            log.warning("sermon %d: %s", sermon_id, exc)
            continue
        except Exception as exc:
            error = exc if isinstance(exc, ModuleError) else ModuleError(str(exc))
            errors.append(ModuleError(f"{target.name}: {error}", retryable=error.retryable))
            statuses[target.name] = "failed"
            with sessions.begin() as session:
                PublicationRepository(session).mark_failed(publication_id, str(exc))
                ActivityRepository(session).record(
                    "publish",
                    f"Publish to {target.name} failed: {exc}",
                    level="error",
                    service_id=content.service_id,
                    detail={"sermon_id": sermon_id, "target": target.name, **actor_detail},
                )
            continue
        with sessions.begin() as session:
            PublicationRepository(session).mark_published(publication_id, ref)
            ActivityRepository(session).record(
                "publish",
                f"Published to {target.name}",
                service_id=content.service_id,
                detail={
                    "sermon_id": sermon_id,
                    "target": target.name,
                    "url": ref.url or ref.external_id,
                    **actor_detail,
                },
            )
            if (vid := version_ids.get(target.name)) is not None:
                ModuleConfigRepository(session).stamp_worked(vid)
        statuses[target.name] = "published"
        log.info(
            "sermon %d: published to %s: %s", sermon_id, target.name, ref.url or ref.external_id
        )
    if errors:
        raise ModuleError(
            "; ".join(str(e) for e in errors), retryable=any(e.retryable for e in errors)
        )
    return statuses


def rebuild_output(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    output_name: str,
) -> str:
    """Run the additive `rebuild()` capability of one configured output.

    The output rebuilds from its own published state (for `static_archive`, the
    S3 publication objects), so no sermons are reprocessed and no unchanged media
    is re-uploaded.
    """
    with sessions() as session:
        _require_active(session)  # a frozen or paused instance never rewrites the archive
    target_config = next((c for c in config.outputs if c.name == output_name), None)
    if target_config is None:
        raise ModuleError(f"no output named {output_name!r}")
    if target_config.type == "static_archive":
        from georg.pipeline.branding import rediscover_static_archive_branding

        try:
            target_config = rediscover_static_archive_branding(config, sessions, target_config)
        except Exception:
            log.warning(
                "brand rediscovery failed for %r; rebuilding with stored branding",
                output_name,
                exc_info=True,
            )
    resolver = make_secret_resolver(sessions)
    output = build_output(
        target_config,
        timezone=config.timezone,
        resolver=resolver,
        data_dir=config.data_dir,
    )
    rebuild = getattr(output, "rebuild", None)
    if not callable(rebuild):
        raise ModuleError(f"output {output_name!r} does not support rebuild")
    rebuild()
    return output_name


@dataclass(frozen=True)
class LegacyJsonlImportResult:
    """Validated bulk-import result; refs are empty for a dry run."""

    output_name: str
    imported: int
    refs: tuple[ExternalRef, ...]
    archive_base: str
    target_urls: dict[str, str]
    source_paths: dict[str, tuple[str, ...]]


def _static_archive_from_config(
    config: GeorgConfig, sessions: sessionmaker[Session], target_config: OutputConfig
) -> "StaticArchiveOutput":
    from georg.modules.outputs.static_archive import StaticArchiveOutput

    output = build_output(
        target_config,
        timezone=config.timezone,
        resolver=make_secret_resolver(sessions),
        data_dir=config.data_dir,
    )
    if not isinstance(output, StaticArchiveOutput):
        raise ModuleError(f"output {target_config.name!r} is not a static_archive output")
    return output


def _build_static_archive_output(
    config: GeorgConfig, sessions: sessionmaker[Session], output_name: str
) -> "StaticArchiveOutput":
    with sessions() as session:
        _require_active(session)
    target_config = next((c for c in config.outputs if c.name == output_name), None)
    if target_config is None:
        raise ModuleError(f"no output named {output_name!r}")
    return _static_archive_from_config(config, sessions, target_config)


def build_static_archive_output_version(
    config: GeorgConfig, sessions: sessionmaker[Session], output_name: str, version_id: int
) -> "StaticArchiveOutput":
    """Build one immutable database output version for object-lifecycle operations."""
    with sessions() as session:
        _require_active(session)
        target_config = output_config_version(session, output_name, version_id)
    return _static_archive_from_config(config, sessions, target_config)


def import_legacy_jsonl(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    output_name: str,
    jsonl_text: str,
    *,
    verify_audio: bool = False,
    dry_run: bool = False,
    head_fn: "HttpHead | None" = None,
) -> LegacyJsonlImportResult:
    """Validate and import bulk legacy JSONL into one static archive.

    Audio rows missing byte size or MIME are HEAD-verified; `--verify-audio`
    semantics force that verification for every audio row. A dry run performs
    the same local validation but writes no object to archive storage.
    """
    from georg.modules.outputs.static_archive.importing import parse_jsonl_rows, verify_audio_url
    from georg.modules.outputs.static_archive.output import ExternalSermonImport

    output = _build_static_archive_output(config, sessions, output_name)
    rows, errors = parse_jsonl_rows(jsonl_text)
    if errors:
        raise ModuleError(
            f"output {output_name!r}: malformed legacy JSONL: " + "; ".join(errors[:10]),
            retryable=False,
        )
    managed_prefixes = (
        f"{output.options.base}/assets/",
        f"{output.options.base}/_meta/",
        f"{output.options.base}/sermons/",
    )
    items: list[ExternalSermonImport] = []
    for row in rows:
        size, mime = row.size, row.mime
        if mime is not None:
            mime = mime.split(";", 1)[0].strip().lower()
        if row.url is not None and (verify_audio or size is None or mime is None):
            verified = verify_audio_url(row.url, head_fn=head_fn, managed_prefixes=managed_prefixes)
            if isinstance(verified, str):
                raise ModuleError(
                    f"output {output_name!r}: audio verification failed for "
                    f"{row.legacy_id!r}: {verified}",
                    retryable=False,
                )
            size, mime = verified
        published_at = row.published_at
        if published_at is not None and published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=UTC)
        items.append(
            ExternalSermonImport(
                legacy_id=row.legacy_id,
                service_date=row.service_date,
                title=row.title,
                url=row.url,
                size=size,
                mime=mime,
                preacher=row.preacher,
                series=row.series,
                occasion=row.occasion,
                scripture=row.scripture,
                topics=row.topics,
                summary=row.summary,
                duration_ms=row.duration_ms,
                key=row.key,
                transcript_markdown=row.transcript_markdown,
                published_at=published_at,
                feed_guid=row.feed_guid,
            )
        )
    refs: tuple[ExternalRef, ...] = ()
    preview_targets: dict[str, str] = {}
    if dry_run:
        preview_targets = output.preview_external_import_targets(items)
    else:
        refs = tuple(output.import_external_sermons(items))
    ordered_items = sorted(items, key=lambda item: (item.service_date.isoformat(), item.legacy_id))
    ref_by_key = (
        {
            output.import_publication_key(item.legacy_id): ref.url
            for item, ref in zip(ordered_items, refs, strict=True)
        }
        if refs
        else {}
    )
    target_urls: dict[str, str] = {}
    for row in rows:
        publication_key = output.import_publication_key(row.legacy_id)
        target = ref_by_key.get(publication_key) or preview_targets.get(publication_key)
        if target is None:
            raise ModuleError(f"output {output_name!r}: internal redirect target resolution failed")
        target_urls[row.legacy_id] = target
    return LegacyJsonlImportResult(
        output_name=output_name,
        imported=len(rows),
        refs=refs,
        archive_base=output.options.base,
        target_urls=target_urls,
        source_paths={row.legacy_id: row.source_paths for row in rows},
    )


def backfill_archive_topics(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    output_name: str,
    *,
    api_key: str | None = None,
    model: str = "gpt-4o-mini",
    base_url: str = "https://api.openai.com/v1",
    taxonomy: Sequence[str] | None = None,
    limit: int | None = None,
    force: bool = False,
    dry_run: bool = False,
    no_rebuild: bool = False,
    concurrency: int = 1,
    chat_client: "TopicChatClient | None" = None,
    progress: Callable[[str], None] | None = None,
) -> "TopicBackfillResult":
    """Backfill curated topics in one static archive's published sermon states."""
    from georg.llm.chat import ChatClient
    from georg.pipeline.topics import (
        DEFAULT_TOPIC_TAXONOMY,
        TopicClassifier,
        backfill_static_archive_topics,
        validate_chat_base_url,
    )

    output = _build_static_archive_output(config, sessions, output_name)
    if chat_client is None:
        if not api_key:
            raise ConfigError("an LLM API key is required for topic backfill")
        validate_chat_base_url(base_url)
        chat_client = ChatClient(base_url=base_url, api_key=api_key, provider="topic-backfill")
    classifier = TopicClassifier(
        chat_client,
        model=model,
        taxonomy=taxonomy or DEFAULT_TOPIC_TAXONOMY,
    )
    return backfill_static_archive_topics(
        output,
        classifier,
        limit=limit,
        force=force,
        dry_run=dry_run,
        no_rebuild=no_rebuild,
        concurrency=concurrency,
        progress=progress,
    )


def import_legacy_sermons(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    output_name: str,
    items: Sequence[Mapping[str, object]],
) -> str:
    """Run the additive `import_external_sermons()` capability of one static archive.

    `items` are JSON-shaped rows committed by the admin import wizard after HEAD
    verification. The module re-validates every row before writing anything, so a
    malformed or unsafe row fails the whole batch with zero partial writes.
    """
    from georg.modules.outputs.static_archive import (
        ExternalSermonImport,
        StaticArchiveOutput,
    )

    with sessions() as session:
        _require_active(session)
    target_config = next((c for c in config.outputs if c.name == output_name), None)
    if target_config is None:
        raise ModuleError(f"no output named {output_name!r}")
    resolver = make_secret_resolver(sessions)
    output = build_output(
        target_config,
        timezone=config.timezone,
        resolver=resolver,
        data_dir=config.data_dir,
    )
    if not isinstance(output, StaticArchiveOutput):
        raise ModuleError(f"output {output_name!r} does not support legacy import")
    existing_topics = {
        str(row["legacy_id"]): tuple(str(topic) for topic in row.get("topics") or ())
        for row in output.imported_legacy_sermons()
    }
    parsed: list[ExternalSermonImport] = []
    for raw in items:
        try:
            legacy_id = str(raw["legacy_id"])
            size_raw = raw.get("size")
            size = int(str(size_raw)) if size_raw is not None else None
            scripture_raw = raw.get("scripture")
            scripture: tuple[str, ...] = ()
            if isinstance(scripture_raw, (list, tuple)):
                scripture = tuple(str(s) for s in scripture_raw)
            duration_raw = raw.get("duration_ms")
            topics: tuple[str, ...] = ()
            topics_raw = raw.get("topics")
            if isinstance(topics_raw, (list, tuple)):
                topics = tuple(str(topic) for topic in topics_raw)
            elif "topics" not in raw:
                topics = existing_topics.get(legacy_id, ())
            parsed.append(
                ExternalSermonImport(
                    legacy_id=legacy_id,
                    service_date=date.fromisoformat(str(raw["service_date"])),
                    title=str(raw["title"]) if raw.get("title") is not None else None,
                    url=str(raw["url"]) if raw.get("url") is not None else None,
                    size=size,
                    mime=str(raw["mime"]) if raw.get("mime") is not None else None,
                    preacher=str(raw["preacher"]) if raw.get("preacher") else None,
                    series=str(raw["series"]) if raw.get("series") else None,
                    occasion=str(raw["occasion"]) if raw.get("occasion") else None,
                    scripture=scripture,
                    topics=topics,
                    summary=str(raw["summary"]) if raw.get("summary") else None,
                    duration_ms=int(str(duration_raw)) if duration_raw is not None else None,
                    key=str(raw["key"]) if raw.get("key") else None,
                    transcript_markdown=(
                        str(raw["transcript_markdown"]) if raw.get("transcript_markdown") else None
                    ),
                    published_at=(
                        datetime.fromisoformat(str(raw["published_at"]))
                        if raw.get("published_at")
                        else None
                    ),
                    feed_guid=str(raw["feed_guid"]) if raw.get("feed_guid") else None,
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ModuleError(
                f"output {output_name!r}: malformed legacy import row: {exc}",
                retryable=False,
            ) from exc
    output.import_external_sermons(parsed)
    log.info("output %s: imported %d legacy sermon(s)", output_name, len(parsed))
    return output_name
