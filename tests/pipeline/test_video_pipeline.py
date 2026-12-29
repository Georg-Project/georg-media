# SPDX-License-Identifier: AGPL-3.0-only
import dataclasses
import json
import re
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_local_run import processors

from georg.core.assets import store_asset
from georg.core.config import GeorgConfig, OutputConfig
from georg.core.errors import ConfigError, ModuleError
from georg.core.types import BoundaryProposal, ExternalRef, SermonMetadata, ServiceBoundaries
from georg.db.engine import session_factory
from georg.db.repositories import ArtifactRepository, SermonRepository, ServiceRepository
from georg.jobs.queue import JobQueue
from georg.media import ffmpeg
from georg.media.video import MP4_MIME
from georg.modules.outputs.youtube import YouTubeOutput
from georg.pipeline import discover, process_service, publish_sermon, render_revision
from georg.pipeline import service as pipeline_service
from georg.storage.local import LocalStore
from georg.web.app import _audio_files, _video_files

BOUNDS = ServiceBoundaries(
    service_start_ms=0, sermon_start_ms=500, sermon_end_ms=1_500, service_end_ms=2_000
)


class TinyDetector:
    version = "tiny-video-detector-1"

    def detect(self, segments, duration_ms, transcript):  # type: ignore[no-untyped-def]
        return BoundaryProposal(boundaries=BOUNDS, confidence=0.9, explanation="tiny fake")


def make_video(path: Path, seconds: float, *, freq: int = 440) -> Path:
    subprocess.run(
        [
            ffmpeg.FFMPEG,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=duration={seconds}:size=160x90:rate=10",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:sample_rate=44100:duration={seconds}",
            "-shortest",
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
    return path


def make_audio(path: Path, seconds: float) -> Path:
    codec = {".m4a": "aac", ".mkv": "alac"}.get(path.suffix, "libmp3lame")
    subprocess.run(
        [
            ffmpeg.FFMPEG,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={seconds}",
            "-c:a",
            codec,
            str(path),
        ],
        check=True,
    )
    return path


def output_options(**extra: Any) -> dict[str, Any]:
    return {
        "client_id": "cid",
        "client_secret": "cs",
        "refresh_token": "rt",
        "video_bitrate_kbps": 300,
        "transition_fade_ms": 0,
        **extra,
    }


def video_config(
    tmp_path: Path, options: dict[str, Any], *, media_name: str = "service.mp4"
) -> GeorgConfig:
    folder = tmp_path / "input" / "SPX 11.01.26"
    folder.mkdir(parents=True)
    media = folder / media_name
    if media.suffix == ".mp3":
        make_audio(media, 2)
    else:
        make_video(media, 2)
    (folder / "notes.txt").write_text("notes", encoding="utf-8")
    return GeorgConfig.model_validate(
        {
            "instance": "test",
            "data_dir": tmp_path / "data",
            "inputs": [
                {
                    "name": "videos",
                    "type": "local_folder",
                    "options": {
                        "root": tmp_path / "input",
                        "folder_pattern": "SPX *",
                        "settle_seconds": 0,
                    },
                }
            ],
            "processors": {
                key: {"type": "unused"}
                for key in ("classifier", "detector", "transcriber", "formatter", "metadata")
            },
            "outputs": [{"name": "yt", "type": "youtube", "options": options}],
            "review": {"require_approval": False},
        }
    )


def tiny_processors():  # type: ignore[no-untyped-def]
    return dataclasses.replace(processors(), detector=TinyDetector())


def process_one(config: GeorgConfig, engine) -> tuple[int, int, int]:  # type: ignore[no-untyped-def]
    sessions = session_factory(engine)
    [service_id] = discover(config, sessions, JobQueue(engine))
    revision_id = process_service(config, sessions, service_id, tiny_processors())
    assert revision_id is not None
    with sessions() as session:
        [sermon] = SermonRepository(session).for_service(service_id)
        return service_id, sermon.id, revision_id


def video_artifacts(engine, service_id: int):  # type: ignore[no-untyped-def]
    with session_factory(engine)() as session:
        return [
            artifact
            for artifact in ArtifactRepository(session).for_service(service_id)
            if artifact.meta.get("name") == "sermon_video"
        ]


class UploadServer:
    def __init__(self) -> None:
        self.initiations: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if request.url.path == "/upload/youtube/v3/videos" and request.method == "POST":
            self.initiations.append(json.loads(request.content))
            return httpx.Response(
                200, headers={"Location": "https://upload.example.test/session/xyz"}
            )
        if request.url.host == "upload.example.test" and request.method == "PUT":
            return httpx.Response(200, json={"id": "video-1"})
        return httpx.Response(404, json={})


def mocked_youtube(config: OutputConfig, server: UploadServer) -> YouTubeOutput:
    client = httpx.Client(transport=httpx.MockTransport(server), timeout=5.0)
    return YouTubeOutput(config, http_client=client, sleep=lambda _: None)


class FileDropTarget:
    name = "archive"
    wants_transcript = False

    def __init__(self, rendition: str) -> None:
        self.renditions = frozenset({rendition})
        self.requests = []

    def find_existing(self, publication_key: str) -> ExternalRef | None:
        return None

    def publish(self, request) -> ExternalRef:  # type: ignore[no-untyped-def]
        self.requests.append(request)
        return ExternalRef(target=self.name, external_id="done")


def add_revision_with_metadata(engine, sermon_id: int, metadata) -> int:  # type: ignore[no-untyped-def]
    with session_factory(engine).begin() as session:
        repo = SermonRepository(session)
        current = repo.current_revision(sermon_id)
        assert current is not None
        return repo.add_revision(
            sermon_id,
            author="user:1",
            boundaries=repo.boundaries(current),
            metadata=metadata,
            transcript_markdown=current.transcript_markdown,
            sermon_audio_artifact_id=current.sermon_audio_artifact_id,
        ).id


def test_video_audio_name_collision_publishes_each_media_type(tmp_path: Path, engine) -> None:  # type: ignore[no-untyped-def]
    config = video_config(
        tmp_path, output_options(video_mode="sermon_only", video_rendition="sermon")
    )
    _service_id, sermon_id, revision_id = process_one(config, engine)
    assert revision_id is not None

    class AudioTarget:
        name = "wordpress"
        renditions = frozenset({"sermon"})
        wants_transcript = False

        def __init__(self) -> None:
            self.requests = []

        def find_existing(self, publication_key: str) -> ExternalRef | None:
            return None

        def publish(self, request) -> ExternalRef:  # type: ignore[no-untyped-def]
            self.requests.append(request)
            return ExternalRef(target=self.name, external_id="done")

    audio = AudioTarget()
    server = UploadServer()
    youtube = mocked_youtube(config.outputs[0], server)
    with session_factory(engine)() as session:
        content = pipeline_service._content(
            session, LocalStore.for_data_dir(config.data_dir), revision_id, config
        )
        artifacts = ArtifactRepository(session).for_service(_service_id)
        revision = SermonRepository(session).revision(revision_id)
        review_audio = _audio_files(
            artifacts, BOUNDS, None, revision.source_part_refs, revision.source_part_refs
        )
    assert next(file for file in review_audio if file.name == "sermon").artifact.mime == (
        "audio/mpeg"
    )
    assert pipeline_service._files_for_target(content, audio)["sermon"].mime == "audio/mpeg"
    assert pipeline_service._files_for_target(content, youtube)["sermon"].mime == MP4_MIME
    without_video = dataclasses.replace(content, video_files={})
    assert "sermon" not in pipeline_service._files_for_target(without_video, youtube)
    without_audio = dataclasses.replace(content, files={})
    assert "sermon" not in pipeline_service._files_for_target(without_audio, audio)
    assert publish_sermon(config, session_factory(engine), sermon_id, outputs=[audio, youtube]) == {
        "wordpress": "published",
        "yt": "published",
    }
    [audio_request] = audio.requests
    assert audio_request.files["sermon"].mime == "audio/mpeg"
    assert "video_chapters" not in audio_request.metadata.extra
    assert server.initiations, "the same rendition name still reaches YouTube as video"


def test_audio_only_pipeline_does_no_video_work(
    tmp_path: Path,
    engine,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    config = video_config(tmp_path, output_options())
    config = config.model_copy(update={"outputs": ()})

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("video renderer called without a video output")

    monkeypatch.setattr(pipeline_service, "render_video", forbidden)
    sessions = session_factory(engine)
    service_id, sermon_id, revision_id = process_one(config, engine)
    render_revision(config, sessions, revision_id, tiny_processors())

    class AudioTarget:
        name = "audio"
        renditions = frozenset()
        wants_transcript = False

        def find_existing(self, publication_key: str) -> ExternalRef | None:
            return None

        def publish(self, request) -> ExternalRef:  # type: ignore[no-untyped-def]
            return ExternalRef(target=self.name, external_id="done")

    assert publish_sermon(config, sessions, sermon_id, outputs=[AudioTarget()]) == {
        "audio": "published"
    }
    assert video_artifacts(engine, service_id) == []


def test_audio_only_source_is_processed_without_a_video_render(tmp_path: Path, engine) -> None:  # type: ignore[no-untyped-def]
    config = video_config(
        tmp_path, output_options(video_mode="sermon_only"), media_name="service.mp3"
    )
    service_id, _sermon_id, revision_id = process_one(config, engine)
    assert revision_id is not None
    assert video_artifacts(engine, service_id) == []


def test_conflicting_video_settings_do_not_block_audio_processing(tmp_path: Path, engine) -> None:  # type: ignore[no-untyped-def]
    config = video_config(tmp_path, output_options(video_mode="sermon_only"))
    first = config.outputs[0]
    second = first.model_copy(
        update={
            "name": "yt2",
            "options": {**first.options, "video_bitrate_kbps": 2_000},
        }
    )
    config = config.model_copy(update={"outputs": (first, second)})

    service_id, sermon_id, revision_id = process_one(config, engine)
    assert revision_id is not None
    assert video_artifacts(engine, service_id) == []
    render_revision(config, session_factory(engine), revision_id, tiny_processors())
    assert video_artifacts(engine, service_id) == []

    class AudioTarget:
        name = "audio"
        renditions = frozenset({"sermon"})
        wants_transcript = False

        def find_existing(self, publication_key: str) -> ExternalRef | None:
            return None

        def publish(self, request) -> ExternalRef:  # type: ignore[no-untyped-def]
            return ExternalRef(target=self.name, external_id="done")

    assert publish_sermon(config, session_factory(engine), sermon_id, outputs=[AudioTarget()]) == {
        "audio": "published"
    }
    with pytest.raises(ModuleError, match="same video rendition"):
        publish_sermon(config, session_factory(engine), sermon_id)


def test_sermon_only_video_rendition_previews_and_publishes_with_chapters(
    tmp_path: Path,
    engine,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    config = video_config(tmp_path, output_options(video_mode="sermon_only"))
    real_render = pipeline_service.render_video
    calls = 0

    def counting_render(*args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        return real_render(*args, **kwargs)

    monkeypatch.setattr(pipeline_service, "render_video", counting_render)
    service_id, sermon_id, revision_id = process_one(config, engine)
    assert calls == 1
    [first_video] = video_artifacts(engine, service_id)

    source = tmp_path / "input" / "SPX 11.01.26" / "service.mp4"
    make_video(source, 2, freq=550)
    reprocessed_id = process_service(
        config, session_factory(engine), service_id, tiny_processors(), reprocess=True
    )
    assert reprocessed_id is not None
    revision_id = reprocessed_id
    assert calls == 2, "replacing the recording in place re-renders the video"
    videos = video_artifacts(engine, service_id)
    assert len(videos) == 2
    assert videos[0].sha256 != videos[1].sha256
    assert videos[0].meta["video_cache_key"] == videos[1].meta["video_cache_key"]
    assert videos[0].meta["video_media_key"] != videos[1].meta["video_media_key"]
    video = videos[-1]
    assert first_video.id != video.id

    assert video.kind == "rendition"
    assert video.mime == MP4_MIME
    assert video.duration_ms is not None and abs(video.duration_ms - 1_000) < 300
    assert video.meta["media_type"] == MP4_MIME
    assert video.meta["video_mode"] == "sermon_only"
    assert video.meta["boundaries"] == [0, 500, 1_500, 2_000]
    assert video.meta["video_chapters"] == [{"start_ms": 0, "title": "Sermon"}]

    with session_factory(engine)() as session:
        service = ServiceRepository(session).get(service_id)
        revision = SermonRepository(session).revision(revision_id)
        legacy_refs = [part.ref for part in service.parts]
        selected = _video_files(
            ArtifactRepository(session).for_service(service_id),
            revision.source_part_refs,
            legacy_refs,
        )
        assert [item.artifact.id for item in selected] == [video.id]
        metadata_before_publish = SermonRepository(session).metadata(revision)

    server = UploadServer()
    output = mocked_youtube(config.outputs[0], server)
    archive = FileDropTarget("sermon_video")
    assert publish_sermon(
        config, session_factory(engine), sermon_id, outputs=[output, archive]
    ) == {"yt": "published", "archive": "published"}
    [archive_request] = archive.requests
    assert archive_request.files["sermon_video"].mime == MP4_MIME
    [initiation] = server.initiations
    description = initiation["snippet"]["description"]
    assert "0:00 Sermon" in description
    assert "video_chapters" not in metadata_before_publish.extra
    with session_factory(engine)() as session:
        stored = SermonRepository(session).metadata(SermonRepository(session).revision(revision_id))
    assert "video_chapters" not in stored.extra


def test_readings_video_lifecycle_caching_and_actionable_publish_error(
    tmp_path: Path,
    engine,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    asset_root = tmp_path / "data"
    intro_ref = store_asset(asset_root, make_video(tmp_path / "intro.mp4", 1).read_bytes(), "mp4")
    outro_ref = store_asset(asset_root, make_video(tmp_path / "outro.mp4", 1).read_bytes(), "mp4")
    options = output_options(
        video_mode="sermon_and_readings", intro_asset=intro_ref, outro_asset=outro_ref
    )
    config = video_config(tmp_path, options)
    sessions = session_factory(engine)
    service_id, sermon_id, first_revision_id = process_one(config, engine)
    assert video_artifacts(engine, service_id) == []
    render_revision(config, sessions, first_revision_id, tiny_processors())
    assert video_artifacts(engine, service_id) == []

    class MissingVideoTarget:
        name = "yt"
        renditions = frozenset({"sermon_video"})
        wants_transcript = False

        def find_existing(self, publication_key: str) -> ExternalRef | None:
            return None

        def publish(self, request):  # type: ignore[no-untyped-def]
            raise AssertionError("publish must wait for the video rendition")

    with pytest.raises(ModuleError, match="add the Scripture reading spans") as excinfo:
        publish_sermon(config, sessions, sermon_id, outputs=[MissingVideoTarget()])
    assert not excinfo.value.retryable

    real_render = pipeline_service.render_video
    calls = 0

    def counting_render(*args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        return real_render(*args, **kwargs)

    monkeypatch.setattr(pipeline_service, "render_video", counting_render)
    with sessions() as session:
        repo = SermonRepository(session)
        first = repo.revision(first_revision_id)
        metadata = repo.metadata(first)
    reading = {"label": "Romans 5:1-11", "start_ms": 200, "end_ms": 700}
    with_readings = metadata.model_copy(
        update={"extra": {**metadata.extra, "video_readings": [reading]}}
    )
    readings_revision_id = add_revision_with_metadata(engine, sermon_id, with_readings)
    render_revision(config, sessions, readings_revision_id, tiny_processors())
    assert calls == 1

    [video] = video_artifacts(engine, service_id)
    assert video.mime == MP4_MIME
    assert video.duration_ms is not None and abs(video.duration_ms - 3_500) < 500
    assert video.meta["video_mode"] == "sermon_and_readings"
    assert video.meta["video_readings"] == [{**reading, "overlay_text": "Romans 5:1-11"}]
    assert video.meta["intro_asset"] == intro_ref
    assert video.meta["outro_asset"] == outro_ref
    assert [chapter["title"] for chapter in video.meta["video_chapters"]] == [
        "Intro",
        "Romans 5:1-11",
        "Sermon",
        "Outro",
    ]

    render_revision(config, sessions, readings_revision_id, tiny_processors())
    assert calls == 1, "unchanged boundaries, readings, assets, and parts reuse the artifact"

    changed_reading = {**reading, "end_ms": 800}
    changed_metadata = with_readings.model_copy(
        update={"extra": {**with_readings.extra, "video_readings": [changed_reading]}}
    )
    changed_id = add_revision_with_metadata(engine, sermon_id, changed_metadata)
    render_revision(config, sessions, changed_id, tiny_processors())
    assert calls == 2, "changed reading spans re-render"

    new_intro_ref = store_asset(
        asset_root, make_video(tmp_path / "intro-v2.mp4", 1, freq=660).read_bytes(), "mp4"
    )
    new_options = {**options, "intro_asset": new_intro_ref}
    new_output = config.outputs[0].model_copy(update={"options": new_options})
    config = config.model_copy(update={"outputs": (new_output,)})
    intro_id = add_revision_with_metadata(engine, sermon_id, changed_metadata)
    render_revision(config, sessions, intro_id, tiny_processors())
    assert calls == 3, "changed intro asset re-renders"

    moved = BOUNDS.model_copy(update={"sermon_end_ms": 1_400})
    with session_factory(engine).begin() as session:
        repo = SermonRepository(session)
        current = repo.current_revision(sermon_id)
        assert current is not None
        moved_id = repo.add_revision(
            sermon_id,
            author="user:1",
            boundaries=moved,
            metadata=repo.metadata(current),
            transcript_markdown=current.transcript_markdown,
        ).id
    render_revision(config, sessions, moved_id, tiny_processors())
    assert calls == 4, "changed boundaries re-render"

    server = UploadServer()
    output = mocked_youtube(config.outputs[0], server)
    assert publish_sermon(config, sessions, sermon_id, outputs=[output]) == {"yt": "published"}
    [initiation] = server.initiations
    description = initiation["snippet"]["description"]
    assert re.search(r"(?m)^\d+:\d\d Romans 5:1-11$", description)
    assert re.search(r"(?m)^\d+:\d\d Sermon$", description)


def static_archive_output_options(**extra: Any) -> dict[str, Any]:
    return {
        "bucket": "sermons-bucket",
        "region": "us-east-2",
        "base_url": "https://sermons.example.org",
        "video_bitrate_kbps": 300,
        "transition_fade_ms": 0,
        **extra,
    }


def archive_video_artifacts(engine, service_id: int):  # type: ignore[no-untyped-def]
    with session_factory(engine)() as session:
        return [
            artifact
            for artifact in ArtifactRepository(session).for_service(service_id)
            if artifact.meta.get("name") == "archive_video"
        ]


def static_archive_video_config(tmp_path: Path, **extra: Any) -> GeorgConfig:
    base = video_config(tmp_path, output_options(video_mode="sermon_only"))
    static_archive = OutputConfig(
        name="archive",
        type="static_archive",
        options=static_archive_output_options(**extra),
    )
    return base.model_copy(update={"outputs": (static_archive,)})


def test_static_archive_default_does_no_video_work(
    tmp_path: Path,
    engine,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    config = static_archive_video_config(tmp_path)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("static archive video renderer called while disabled")

    monkeypatch.setattr(pipeline_service, "render_video", forbidden)
    service_id, _sermon_id, revision_id = process_one(config, engine)
    assert revision_id is not None
    assert archive_video_artifacts(engine, service_id) == []


def test_static_archive_video_renders_dec005_archive_profile(tmp_path: Path, engine) -> None:  # type: ignore[no-untyped-def]
    config = static_archive_video_config(tmp_path, include_sermon_video=True)
    service_id, sermon_id, revision_id = process_one(config, engine)
    assert revision_id is not None
    [video] = archive_video_artifacts(engine, service_id)
    path = LocalStore.for_data_dir(config.data_dir).path(video.sha256)

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_entries",
            "stream=codec_type,codec_name,width,height,avg_frame_rate",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    streams = json.loads(probe)["streams"]
    video_stream = next(stream for stream in streams if stream["codec_type"] == "video")
    audio_stream = next(stream for stream in streams if stream["codec_type"] == "audio")
    assert video_stream["codec_name"] == "h264"
    assert (video_stream["width"], video_stream["height"]) == (1280, 720)
    assert video_stream["avg_frame_rate"] == "30/1"
    assert audio_stream["codec_name"] == "aac"
    data = path.read_bytes()
    assert data.find(b"moov") < data.find(b"mdat"), "archive MP4 must use faststart ordering"
    assert video.meta["video_mode"] == "sermon_only"

    target = FileDropTarget("archive_video")
    assert publish_sermon(config, session_factory(engine), sermon_id, outputs=[target]) == {
        "archive": "published"
    }
    assert target.requests[0].files["archive_video"].mime == MP4_MIME
    assert target.requests[0].files["archive_video"].sha256 == video.sha256


def test_static_archive_video_audio_only_source_skips_video_gracefully(
    tmp_path: Path, engine
) -> None:  # type: ignore[no-untyped-def]
    config = static_archive_video_config(tmp_path, include_sermon_video=True)
    source = tmp_path / "input" / "SPX 11.01.26" / "service.mp4"
    source.unlink()
    make_audio(source.with_suffix(".mp3"), 2)
    service_id, _sermon_id, revision_id = process_one(config, engine)
    assert revision_id is not None
    assert archive_video_artifacts(engine, service_id) == []


def test_youtube_and_static_archive_video_outputs_coexist_without_collision(
    tmp_path: Path,
) -> None:
    base = video_config(tmp_path, output_options(video_mode="sermon_only"))
    archive = OutputConfig(
        name="archive",
        type="static_archive",
        options=static_archive_output_options(include_sermon_video=True, video_mode="sermon_only"),
    )
    config = base.model_copy(update={"outputs": (base.outputs[0], archive)})
    requirements = pipeline_service._video_requirements(
        config,
        BOUNDS,
        metadata=SermonMetadata(title="Sermon", service_date=date(2026, 11, 1)),
        source_part_refs=[],
    )
    by_output = {requirement.output_name: requirement for requirement in requirements}
    assert set(by_output) == {"yt", "archive"}
    assert by_output["yt"].rendition == "sermon_video"
    assert by_output["yt"].profile.width == 1920
    assert by_output["yt"].profile.height == 1080
    assert by_output["archive"].rendition == "archive_video"
    assert (by_output["archive"].profile.width, by_output["archive"].profile.height) == (1280, 720)
    assert by_output["archive"].profile.fps == 30
    assert by_output["archive"].profile.video_bitrate_kbps == 300
    assert by_output["archive"].profile.audio_bitrate_kbps == 128
    assert by_output["archive"].cache_key != by_output["yt"].cache_key
    assert pipeline_service.video_rendition_names(config.outputs) == {
        "sermon_video",
        "archive_video",
    }


def test_odd_archive_video_dimensions_are_config_errors() -> None:
    output = OutputConfig(
        name="archive",
        type="static_archive",
        options=static_archive_output_options(
            include_sermon_video=True, video_width=1279, video_height=720
        ),
    )
    with pytest.raises(ConfigError, match="invalid video options"):
        pipeline_service._parse_video_options(output, output.options)


def test_static_archive_mixed_audio_video_parts_do_not_block_sermon_audio(
    tmp_path: Path, engine
) -> None:  # type: ignore[no-untyped-def]
    config = static_archive_video_config(tmp_path, include_sermon_video=True)
    folder = tmp_path / "input" / "SPX 11.01.26"
    make_audio(folder / "0-audio.mkv", 1)
    service_id, _sermon_id, revision_id = process_one(config, engine)
    assert revision_id is not None
    assert archive_video_artifacts(engine, service_id) == []
    with session_factory(engine)() as session:
        artifacts = ArtifactRepository(session).for_service(service_id)
    assert any(artifact.meta.get("name") == "sermon" for artifact in artifacts)


def test_unused_audio_only_part_does_not_block_video_rendering(tmp_path: Path, engine) -> None:  # type: ignore[no-untyped-def]
    config = static_archive_video_config(tmp_path, include_sermon_video=True)
    folder = tmp_path / "input" / "SPX 11.01.26"
    make_audio(folder / "z-unused-audio.mkv", 1)
    service_id, _sermon_id, revision_id = process_one(config, engine)
    assert revision_id is not None
    assert archive_video_artifacts(engine, service_id) != []


def test_packet_duration_mismatch_does_not_turn_mixed_parts_into_render_failure(
    tmp_path: Path, engine, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    config = static_archive_video_config(tmp_path, include_sermon_video=True)
    folder = tmp_path / "input" / "SPX 11.01.26"
    audio_part = folder / "0-audio.m4a"
    make_audio(audio_part, 1)
    container_ms = ffmpeg.probe_media(audio_part).duration_ms
    packet_ms = ffmpeg.packet_audio_duration_media(audio_part)
    assert container_ms < 1_005 < packet_ms
    monkeypatch.setattr(
        f"{__name__}.BOUNDS",
        ServiceBoundaries(
            service_start_ms=0,
            sermon_start_ms=1_005,
            sermon_end_ms=1_500,
            service_end_ms=3_000,
        ),
    )

    service_id, _sermon_id, revision_id = process_one(config, engine)

    assert revision_id is not None
    assert archive_video_artifacts(engine, service_id) == []
    with session_factory(engine)() as session:
        artifacts = ArtifactRepository(session).for_service(service_id)
    assert any(artifact.meta.get("name") == "sermon" for artifact in artifacts)


def test_audio_only_decoded_tail_does_not_block_review(
    tmp_path: Path, engine, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    config = static_archive_video_config(tmp_path, include_sermon_video=True)
    folder = tmp_path / "input" / "SPX 11.01.26"
    (folder / "service.mp4").unlink()
    make_audio(folder / "service.m4a", 1)
    monkeypatch.setattr(
        f"{__name__}.BOUNDS",
        ServiceBoundaries(
            service_start_ms=0,
            sermon_start_ms=500,
            sermon_end_ms=1_005,
            service_end_ms=1_005,
        ),
    )

    service_id, _sermon_id, revision_id = process_one(config, engine)

    assert revision_id is not None
    assert archive_video_artifacts(engine, service_id) == []


def test_delayed_audio_video_part_skips_video_without_blocking_review(
    tmp_path: Path, engine
) -> None:  # type: ignore[no-untyped-def]
    config = static_archive_video_config(tmp_path, include_sermon_video=True)
    folder = tmp_path / "input" / "SPX 11.01.26"
    (folder / "service.mp4").unlink()
    subprocess.run(
        [
            ffmpeg.FFMPEG,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=duration=4:size=160x90:rate=10",
            "-itsoffset",
            "0.5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=3",
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(folder / "service.mkv"),
        ],
        check=True,
    )

    service_id, _sermon_id, revision_id = process_one(config, engine)

    assert revision_id is not None
    assert archive_video_artifacts(engine, service_id) == []
