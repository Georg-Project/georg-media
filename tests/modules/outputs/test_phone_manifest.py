# SPDX-License-Identifier: AGPL-3.0-only
"""Offline tests for Dial-a-Sermon phone renditions, manifest, and legacy service import."""

import hashlib
import json
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from georg.cli import scan_phone_service_files
from georg.core.errors import ModuleError
from georg.core.types import ArtifactRef, PublicationRequest
from georg.media import ffmpeg
from georg.modules.outputs.static_archive import render
from georg.modules.outputs.static_archive.output import (
    PHONE_CHUNK_MAX_BYTES,
    PHONE_CHUNK_MAX_SECONDS,
    STATE_SCHEMA_PHONE_SERVICE,
    ExternalSermonImport,
    StaticArchiveOutput,
    _probe_audio_duration_ms,
)

from .test_static_archive import AUDIO, FakeS3, make_output, make_request


def artifact(path: Path, data: bytes, duration_ms: int) -> ArtifactRef:
    path.write_bytes(data)
    return ArtifactRef(
        path=path,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        mime="audio/mpeg",
        duration_ms=duration_ms,
    )


def generated_mp3(path: Path, duration_s: float = 3.0) -> bytes:
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=22050:duration={duration_s}",
            "-ac",
            "1",
            "-b:a",
            "48k",
            str(path),
        ],
        check=True,
    )
    return path.read_bytes()


def generated_artifact(path: Path, duration_s: float = 3.0) -> ArtifactRef:
    data = generated_mp3(path, duration_s)
    return ArtifactRef(
        path=path,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        mime="audio/mpeg",
        duration_ms=ffmpeg.probe(path).duration_ms,
    )


def add_phone_renditions(
    request: PublicationRequest,
    tmp_path: Path,
    *,
    sermon: bytes | None = b"sermon phone rendition",
    service: bytes | None = b"service phone rendition",
) -> None:
    if sermon is not None:
        request.files["sermon_phone"] = artifact(tmp_path / "sermon-phone.mp3", sermon, 1_065_000)
    if service is not None:
        request.files["service_phone"] = artifact(
            tmp_path / "service-phone.mp3", service, 3_920_000
        )


def publication_states(store: FakeS3) -> list[dict[str, Any]]:
    return [
        json.loads(store.objects[key])
        for key in sorted(store.objects)
        if key.startswith("_meta/publications/") and key.endswith(".json")
    ]


def phone_options() -> dict[str, Any]:
    return {
        "phone_sermon_rendition": "sermon_phone",
        "phone_service_rendition": "service_phone",
    }


def unchunked_output(store: FakeS3, **kwargs: Any) -> StaticArchiveOutput:
    return make_output(
        store,
        phone_chunk_max_seconds=10**9,
        phone_chunk_max_bytes=10**12,
        **kwargs,
    )


def test_phone_renditions_upload_and_manifest_is_deterministic(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(store, **phone_options())
    assert output.renditions == frozenset({"sermon", "sermon_phone", "service_phone"})

    request = make_request(tmp_path, occasion="Christmas Eve")
    request = request.model_copy(
        update={"metadata": request.metadata.model_copy(update={"title": None})}
    )
    add_phone_renditions(request, tmp_path)
    output.publish(request)

    state = publication_states(store)[0]
    sermon_audio = state["phone_audio"]["sermon"]
    service_audio = state["phone_audio"]["service"]
    assert sermon_audio["key"].startswith("assets/media/")
    assert service_audio["key"].startswith("assets/media/")
    assert sermon_audio["key"] in store.objects
    assert service_audio["key"] in store.objects
    assert store.cache_control[sermon_audio["key"]] == "public, max-age=31536000, immutable"
    assert store.cache_control[service_audio["key"]] == "public, max-age=31536000, immutable"

    manifest_bytes = store.objects["phone/manifest.json"]
    assert store.content_types["phone/manifest.json"] == "application/json; charset=utf-8"
    assert store.cache_control["phone/manifest.json"] == "public, max-age=60"
    manifest = json.loads(manifest_bytes)
    assert manifest["schema"] == 1
    assert manifest["church_name"] == "Example Church"
    assert manifest["generated_at"] == state["updated_at"]
    assert manifest["greeting_audio_url"] is None
    assert len(manifest["items"]) == 1
    item = manifest["items"][0]
    assert item["title"] is None
    assert item["occasion"] == "Christmas Eve"
    assert item["preacher"] == "Jane Doe"
    assert item["sermon_audio_url"] == f"https://sermons.example.org/{sermon_audio['key']}"
    assert item["sermon_audio_urls"] == [item["sermon_audio_url"]]
    assert item["sermon_duration_s"] == 1065
    assert item["service_audio_url"] == f"https://sermons.example.org/{service_audio['key']}"
    assert item["service_audio_urls"] == [item["service_audio_url"]]
    assert item["service_duration_s"] == 3920

    output.rebuild()
    assert store.objects["phone/manifest.json"] == manifest_bytes


def test_phone_chunk_defaults_match_telephony_contract() -> None:
    assert PHONE_CHUNK_MAX_SECONDS == 300
    assert PHONE_CHUNK_MAX_BYTES == 8 * 1024 * 1024


def test_incomplete_phone_chunk_list_disables_that_track() -> None:
    output = unchunked_output(FakeS3(), **phone_options())
    state = {
        "state": "published",
        "service_date": "2026-12-24",
        "slug": "2026-12-24-christmas-eve",
        "metadata": render.normalized_metadata({}),
        "audio": {
            "key": "assets/media/main.mp3",
            "sha256": "0" * 64,
            "size": 1,
            "mime": "audio/mpeg",
            "duration_ms": 1000,
        },
        "phone_audio": {
            "service": {
                "key": "assets/media/good-chunk.mp3",
                "sha256": "1" * 64,
                "size": 1,
                "mime": "audio/mpeg",
                "duration_ms": 1000,
                "chunks": [
                    {
                        "key": "assets/media/good-chunk.mp3",
                        "sha256": "1" * 64,
                        "size": 1,
                        "mime": "audio/mpeg",
                        "duration_ms": 1000,
                    },
                    {"mime": "audio/mpeg"},
                ],
            }
        },
        "updated_at": "2026-12-26T00:00:00+00:00",
    }

    item = json.loads(render.phone_manifest_json(output.options, [state]))["items"][0]

    assert item["sermon_audio_urls"] == [item["sermon_audio_url"]]
    assert item["service_audio_url"] is None
    assert item["service_audio_urls"] == []


def test_phone_audio_under_threshold_stays_one_chunk(tmp_path: Path) -> None:
    service_file = tmp_path / "service-phone.mp3"
    service_artifact = generated_artifact(service_file, duration_s=1.0)
    store = FakeS3()
    output = make_output(
        store,
        phone_chunk_max_seconds=2,
        phone_chunk_max_bytes=service_artifact.size + 1000,
        **phone_options(),
    )
    request = make_request(tmp_path)
    request.files["service_phone"] = service_artifact
    output.publish(request)

    entry = publication_states(store)[0]["phone_audio"]["service"]
    assert len(entry["chunks"]) == 1
    assert entry["chunks"][0]["sha256"] == service_artifact.sha256
    assert entry["chunks"][0]["size"] == service_artifact.size
    assert entry["sha256"] == service_artifact.sha256
    assert entry["duration_ms"] == service_artifact.duration_ms

    item = json.loads(store.objects["phone/manifest.json"])["items"][0]
    assert item["service_audio_urls"] == [item["service_audio_url"]]


@pytest.mark.parametrize(
    ("max_seconds", "max_bytes"),
    [(1, 100_000), (10, 8_000)],
    ids=["duration-limit", "byte-limit"],
)
def test_published_phone_audio_splits_into_ordered_chunks(
    tmp_path: Path, max_seconds: int, max_bytes: int
) -> None:
    service_file = tmp_path / "service-phone.mp3"
    service_artifact = generated_artifact(service_file, duration_s=3.0)
    store = FakeS3()
    output = make_output(
        store,
        phone_chunk_max_seconds=max_seconds,
        phone_chunk_max_bytes=max_bytes,
        **phone_options(),
    )
    request = make_request(tmp_path)
    request.files["service_phone"] = service_artifact
    output.publish(request)

    entry = publication_states(store)[0]["phone_audio"]["service"]
    chunks = entry["chunks"]
    assert len(chunks) > 1
    assert all(chunk["size"] <= max_bytes for chunk in chunks)
    assert all(int(chunk["duration_ms"]) <= max_seconds * 1000 for chunk in chunks)
    assert all(chunk["key"] in store.objects for chunk in chunks)
    assert entry["key"] == chunks[0]["key"]
    assert entry["sha256"] == chunks[0]["sha256"]
    assert entry["size"] == chunks[0]["size"]
    assert entry["duration_ms"] == service_artifact.duration_ms
    chunk_duration = sum(int(chunk["duration_ms"]) for chunk in chunks)
    assert abs(chunk_duration - int(service_artifact.duration_ms)) <= 100

    item = json.loads(store.objects["phone/manifest.json"])["items"][0]
    expected_urls = [f"https://sermons.example.org/{chunk['key']}" for chunk in chunks]
    assert item["service_audio_urls"] == expected_urls
    assert item["service_audio_url"] == expected_urls[0]
    manifest_bytes = store.objects["phone/manifest.json"]
    output.rebuild()
    assert store.objects["phone/manifest.json"] == manifest_bytes


def test_mp3_duration_probe_prefers_packet_duration(monkeypatch: Any) -> None:
    monkeypatch.setattr(ffmpeg, "packet_audio_duration_ms", lambda path: 3056)
    monkeypatch.setattr(
        ffmpeg,
        "probe",
        lambda path: ffmpeg.MediaInfo(
            duration_ms=3000,
            has_audio=True,
            has_video=False,
            sample_rate=22050,
            channels=1,
        ),
    )

    assert _probe_audio_duration_ms(b"mp3 bytes", ".mp3") == 3056


def test_chunk_duration_falls_back_to_packets_when_metadata_probe_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    service_file = tmp_path / "service-phone.mp3"
    service_artifact = generated_artifact(service_file, duration_s=3.0)

    def fail_probe(path: Path) -> Any:
        raise ffmpeg.MediaError(f"{path}: duration unknown")

    monkeypatch.setattr(ffmpeg, "probe", fail_probe)
    store = FakeS3()
    output = make_output(
        store,
        phone_chunk_max_seconds=1,
        phone_chunk_max_bytes=100_000,
        **phone_options(),
    )
    request = make_request(tmp_path)
    request.files["service_phone"] = service_artifact
    output.publish(request)

    chunks = publication_states(store)[0]["phone_audio"]["service"]["chunks"]
    assert len(chunks) > 1
    assert all(isinstance(chunk["duration_ms"], int) for chunk in chunks)
    assert abs(sum(chunk["duration_ms"] for chunk in chunks) - service_artifact.duration_ms) <= 100


def test_legacy_phone_import_chunks_and_is_idempotent(tmp_path: Path) -> None:
    legacy = tmp_path / "2026-12-20.mp3"
    generated_mp3(legacy, duration_s=3.0)
    input_duration_ms = ffmpeg.packet_audio_duration_ms(legacy)
    store = FakeS3()
    output = make_output(
        store,
        phone_chunk_max_seconds=1,
        phone_chunk_max_bytes=100_000,
        **phone_options(),
    )

    result = output.import_phone_service_files([(date(2026, 12, 20), legacy)])

    state = publication_states(store)[0]
    entry = state["phone_audio"]["service"]
    chunks = entry["chunks"]
    assert len(chunks) > 1
    assert result.uploaded == len(chunks)
    assert result.created == 1
    assert entry["duration_ms"] == input_duration_ms
    assert entry["key"] == chunks[0]["key"]
    assert all(
        store.cache_control[chunk["key"]] == "public, max-age=31536000, immutable"
        for chunk in chunks
    )
    assert abs(sum(int(chunk["duration_ms"]) for chunk in chunks) - input_duration_ms) <= 100

    item = json.loads(store.objects["phone/manifest.json"])["items"][0]
    assert item["service_audio_urls"] == [
        f"https://sermons.example.org/{chunk['key']}" for chunk in chunks
    ]
    assert item["service_audio_url"] == item["service_audio_urls"][0]

    before_state = dict(state)
    object_count = len(store.objects)
    rerun = output.import_phone_service_files([(date(2026, 12, 20), legacy)])
    assert rerun.uploaded == 0
    assert rerun.attached == 0
    assert rerun.created == 0
    assert rerun.unchanged == 1
    assert publication_states(store)[0] == before_state
    assert len(store.objects) == object_count


def test_unprobeable_phone_chunk_fails_instead_of_storing_null_duration(
    monkeypatch: Any,
) -> None:
    output = make_output(
        FakeS3(),
        phone_chunk_max_seconds=10,
        phone_chunk_max_bytes=300,
    )

    def fake_segment_audio_copy(
        source: Path, output_dir: Path, segment_seconds: float
    ) -> list[Path]:
        path = output_dir / "chunk-00000.mp3"
        path.write_bytes(b"not valid mp3")
        return [path]

    monkeypatch.setattr(ffmpeg, "segment_audio_copy", fake_segment_audio_copy)

    with pytest.raises(ModuleError, match="could not verify phone audio chunk duration"):
        output._phone_audio_parts(b"x" * 500, "audio/mpeg", 4000)


def test_oversized_vbr_chunk_resegments_with_shorter_duration(monkeypatch: Any) -> None:
    output = make_output(
        FakeS3(),
        duration_prober=lambda data, suffix: 1000,
        phone_chunk_max_seconds=10,
        phone_chunk_max_bytes=300,
    )
    segment_lengths: list[float] = []

    def fake_segment_audio_copy(
        source: Path, output_dir: Path, segment_seconds: float
    ) -> list[Path]:
        segment_lengths.append(segment_seconds)
        chunk_size = 400 if segment_seconds == 2 else 100
        paths = []
        for index in range(2):
            path = output_dir / f"chunk-{index:05d}.mp3"
            path.write_bytes(bytes([index + 1]) * chunk_size)
            paths.append(path)
        return paths

    monkeypatch.setattr(ffmpeg, "segment_audio_copy", fake_segment_audio_copy)

    parts = output._phone_audio_parts(b"x" * 500, "audio/mpeg", 4000)

    assert segment_lengths == [2.0, 1.5]
    assert len(parts) == 2
    assert all(part["size"] <= 300 for part in parts)


def test_phone_manifest_omitted_when_phone_renditions_disabled(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(store)
    output.publish(make_request(tmp_path))
    assert output.renditions == frozenset({"sermon"})
    assert "phone/manifest.json" not in store.objects


def test_disabling_phone_renditions_removes_stale_manifest(tmp_path: Path) -> None:
    store = FakeS3()
    enabled = unchunked_output(store, **phone_options())
    enabled.publish(make_request(tmp_path))
    assert "phone/manifest.json" in store.objects

    disabled = unchunked_output(store)
    disabled.rebuild()
    assert "phone/manifest.json" not in store.objects


def test_phone_manifest_preserves_prior_slot_when_republish_lacks_replacement(
    tmp_path: Path,
) -> None:
    store = FakeS3()
    output = unchunked_output(store, **phone_options())
    request = make_request(tmp_path)
    add_phone_renditions(request, tmp_path)
    output.publish(request)
    original_service = publication_states(store)[0]["phone_audio"]["service"]

    republish = make_request(tmp_path, title="Updated title")
    republish.files["sermon_phone"] = artifact(
        tmp_path / "sermon-phone-2.mp3", b"replacement sermon phone", 1_000_000
    )
    output.publish(republish)

    state = publication_states(store)[0]
    assert state["phone_audio"]["service"] == original_service
    assert (
        state["phone_audio"]["sermon"]["sha256"]
        == hashlib.sha256(b"replacement sermon phone").hexdigest()
    )


def test_legacy_imported_sermon_falls_back_to_main_audio(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(store, **phone_options())
    output.import_external_sermons(
        [
            ExternalSermonImport(
                legacy_id="legacy-1",
                service_date=date(2020, 12, 24),
                title=None,
                occasion="Christmas Eve",
                preacher="Rev. Example",
                url="https://legacy.example.org/2020-12-24.mp3",
                size=12345,
                mime="audio/mpeg",
                duration_ms=1_200_000,
            )
        ]
    )

    manifest = json.loads(store.objects["phone/manifest.json"])
    assert len(manifest["items"]) == 1
    item = manifest["items"][0]
    assert item["title"] is None
    assert item["sermon_audio_url"] == "https://legacy.example.org/2020-12-24.mp3"
    assert item["sermon_audio_urls"] == [item["sermon_audio_url"]]
    assert item["sermon_duration_s"] == 1200
    assert item["service_audio_url"] is None
    assert item["service_audio_urls"] == []


def test_phone_limit_orders_newest_first(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(store, phone_limit=2, **phone_options())
    for number, day in enumerate((date(2026, 12, 20), date(2026, 12, 24), date(2026, 12, 25))):
        request = make_request(
            tmp_path,
            key=f"georg:test:service-{number}:archive",
            title=f"Service {number}",
            service_date=day,
        )
        add_phone_renditions(
            request,
            tmp_path,
            sermon=f"sermon {number}".encode(),
            service=f"service {number}".encode(),
        )
        output.publish(request)

    unlimited = json.loads(store.objects["phone/manifest.json"])
    assert [item["date"] for item in unlimited["items"]] == [
        "2026-12-25",
        "2026-12-24",
    ]
    assert [item["title"] for item in unlimited["items"]] == ["Service 2", "Service 1"]

    unlimited_output = unchunked_output(FakeS3(), phone_limit=0, **phone_options())
    states = publication_states(store)
    assert unlimited_output.options.phone_limit == 0
    direct = json.loads(render.phone_manifest_json(unlimited_output.options, states))
    assert len(direct["items"]) == 3
    assert direct["generated_at"] == max(state["updated_at"] for state in states)


def test_legacy_phone_service_import_attaches_creates_excludes_and_is_idempotent(
    tmp_path: Path,
) -> None:
    store = FakeS3()
    output = unchunked_output(
        store,
        duration_prober=lambda data, suffix: 3_920_000,
        **phone_options(),
    )
    request = make_request(tmp_path, service_date=date(2026, 12, 24), title="Christmas Eve")
    output.publish(request)

    import_dir = tmp_path / "legacy-phone"
    import_dir.mkdir()
    matched = import_dir / "2026-12-24.mp3"
    service_only = import_dir / "2026-12-20.mp3"
    matched.write_bytes(b"legacy matched service")
    service_only.write_bytes(b"legacy service only")

    result = output.import_phone_service_files(
        [(date(2026, 12, 24), matched), (date(2026, 12, 20), service_only)]
    )
    assert result.files == 2
    assert result.uploaded == 2
    assert result.attached == 1
    assert result.created == 1
    assert result.unchanged == 0

    states = publication_states(store)
    sermon_state = next(state for state in states if not state.get("phone_service_only"))
    only_state = next(state for state in states if state.get("phone_service_only"))
    assert sermon_state["metadata"]["title"] == "Christmas Eve"
    assert sermon_state["audio"]["sha256"] == hashlib.sha256(AUDIO).hexdigest()
    assert (
        sermon_state["phone_audio"]["service"]["sha256"]
        == hashlib.sha256(b"legacy matched service").hexdigest()
    )
    assert only_state["service_date"] == "2026-12-20"
    assert only_state["schema"] == STATE_SCHEMA_PHONE_SERVICE
    assert only_state["state"] == "published"
    assert "canonical_path" not in only_state
    assert only_state["phone_audio"]["service"]["duration_ms"] == 3_920_000

    manifest = json.loads(store.objects["phone/manifest.json"])
    by_date = {item["date"]: item for item in manifest["items"]}
    assert by_date["2026-12-24"]["sermon_audio_url"].endswith(f"/{sermon_state['audio']['key']}")
    assert by_date["2026-12-24"]["service_audio_url"].endswith(
        f"/{sermon_state['phone_audio']['service']['key']}"
    )
    assert by_date["2026-12-20"]["sermon_audio_url"] is None
    assert by_date["2026-12-20"]["service_audio_url"].endswith(
        f"/{only_state['phone_audio']['service']['key']}"
    )
    assert by_date["2026-12-20"]["service_duration_s"] == 3920

    for key in ("index.html", "feed.xml", "catalog.json", "search/index.json"):
        assert "2026-12-20" not in store.objects[key].decode(errors="ignore")
    assert not any(key.startswith("sermons/2026/2026-12-20") for key in store.objects)

    sermon_state_bytes = store.objects[output._state_key(sermon_state["publication_key"])]
    only_state_bytes = store.objects[output._state_key(only_state["publication_key"])]
    second = output.import_phone_service_files(
        [(date(2026, 12, 24), matched), (date(2026, 12, 20), service_only)]
    )
    assert second.uploaded == 0
    assert second.attached == 0
    assert second.created == 0
    assert second.unchanged == 2
    assert store.objects[output._state_key(sermon_state["publication_key"])] == sermon_state_bytes
    assert store.objects[output._state_key(only_state["publication_key"])] == only_state_bytes


def test_legacy_sermon_reimport_preserves_phone_service(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(
        store,
        duration_prober=lambda data, suffix: 3_920_000,
        **phone_options(),
    )
    imported = ExternalSermonImport(
        legacy_id="legacy-1",
        service_date=date(2020, 12, 24),
        title=None,
        occasion="Christmas Eve",
        url="https://legacy.example.org/2020-12-24.mp3",
        size=12345,
        mime="audio/mpeg",
    )
    output.import_external_sermons([imported])

    legacy_service = tmp_path / "2020-12-24.mp3"
    legacy_service.write_bytes(b"legacy full service")
    assert output.import_phone_service_files([(date(2020, 12, 24), legacy_service)]).attached == 1
    service_audio = publication_states(store)[0]["phone_audio"]["service"]

    corrected = ExternalSermonImport(
        legacy_id="legacy-1",
        service_date=date(2020, 12, 24),
        title="Corrected title",
        occasion="Christmas Eve",
        url="https://legacy.example.org/2020-12-24.mp3",
        size=12345,
        mime="audio/mpeg",
    )
    output.import_external_sermons([corrected])

    state = publication_states(store)[0]
    assert state["metadata"]["title"] == "Corrected title"
    assert state["phone_audio"]["service"] == service_audio
    manifest = json.loads(store.objects["phone/manifest.json"])
    assert manifest["items"][0]["service_audio_url"] is not None


def test_legacy_date_correction_drops_service_audio_from_old_date(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(
        store,
        duration_prober=lambda data, suffix: 3_920_000,
        **phone_options(),
    )

    def import_at(service_date: date) -> None:
        output.import_external_sermons(
            [
                ExternalSermonImport(
                    legacy_id="legacy-1",
                    service_date=service_date,
                    title="Corrected title",
                    occasion="Christmas",
                    url="https://legacy.example.org/christmas.mp3",
                    size=12345,
                    mime="audio/mpeg",
                )
            ]
        )

    import_at(date(2020, 12, 24))
    legacy_service = tmp_path / "2020-12-24.mp3"
    legacy_service.write_bytes(b"wrong-date full service")
    assert output.import_phone_service_files([(date(2020, 12, 24), legacy_service)]).attached == 1
    assert publication_states(store)[0]["phone_audio"]["service"]

    import_at(date(2020, 12, 25))

    state = publication_states(store)[0]
    assert state["service_date"] == "2020-12-25"
    assert "phone_audio" not in state
    manifest = json.loads(store.objects["phone/manifest.json"])
    assert manifest["items"][0]["date"] == "2020-12-25"
    assert manifest["items"][0]["service_audio_url"] is None


def test_service_only_audio_joins_sermon_published_later(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(
        store,
        duration_prober=lambda data, suffix: 3_920_000,
        **phone_options(),
    )
    legacy = tmp_path / "2026-12-20.mp3"
    legacy.write_bytes(b"legacy service only")
    output.import_phone_service_files([(date(2026, 12, 20), legacy)])

    request = make_request(
        tmp_path,
        key="georg:test:later-sermon:archive",
        service_date=date(2026, 12, 20),
        title="Later sermon",
    )
    output.publish(request)

    manifest = json.loads(store.objects["phone/manifest.json"])
    assert len(manifest["items"]) == 1
    item = manifest["items"][0]
    assert item["id"] != "2026-12-20"
    assert item["sermon_audio_url"] is not None
    assert item["service_audio_url"] is not None
    assert item["service_duration_s"] == 3920


def test_empty_phone_service_import_still_rebuilds_once(monkeypatch: Any) -> None:
    output = unchunked_output(FakeS3(), **phone_options())
    builds = 0

    def build(*args: Any, **kwargs: Any) -> None:
        nonlocal builds
        builds += 1

    monkeypatch.setattr(output, "_build_site", build)
    result = output.import_phone_service_files([])
    assert result.files == 0
    assert builds == 1


def test_scan_phone_service_files_skips_invalid_mp3_names(tmp_path: Path) -> None:
    valid = tmp_path / "2026-12-24.mp3"
    valid.write_bytes(b"mp3")
    (tmp_path / "not-a-date.mp3").write_bytes(b"mp3")
    (tmp_path / "2026-02-30.mp3").write_bytes(b"mp3")
    (tmp_path / "2026-12-24.txt").write_text("not audio")
    files, invalid = scan_phone_service_files(tmp_path)
    assert files == [(date(2026, 12, 24), valid)]
    assert invalid == ["2026-02-30.mp3", "not-a-date.mp3"]


def fake_pcm_transcoder(data: bytes) -> bytes:
    return (hashlib.sha256(data).digest() * 20)[:640]


def test_phone_stream_pcm_uploads_immutable_objects_and_manifest_urls(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=True,
        pcm_transcoder=fake_pcm_transcoder,
    )
    request = make_request(tmp_path)
    add_phone_renditions(request, tmp_path)
    output.publish(request)

    state = publication_states(store)[0]
    for slot in ("sermon", "service"):
        pcm = state["phone_audio"][slot]["pcm"]
        assert pcm["key"].startswith("assets/media/")
        assert pcm["key"].endswith(".pcm")
        assert pcm["sha256"] in pcm["key"]
        assert pcm["size"] == 640
        assert pcm["duration_ms"] == 20
        assert pcm["encoding"] == "pcm_s16le"
        assert pcm["sample_rate"] == 16000
        assert pcm["channels"] == 1
        assert store.objects[pcm["key"]] == fake_pcm_transcoder(
            request.files[f"{slot}_phone"].path.read_bytes()
        )
        assert store.content_types[pcm["key"]] == "application/octet-stream"
        assert store.cache_control[pcm["key"]] == "public, max-age=31536000, immutable"

    item = json.loads(store.objects["phone/manifest.json"])["items"][0]
    assert item["sermon_pcm_url"] == (
        f"https://sermons.example.org/{state['phone_audio']['sermon']['pcm']['key']}"
    )
    assert item["service_pcm_url"] == (
        f"https://sermons.example.org/{state['phone_audio']['service']['pcm']['key']}"
    )


def test_phone_stream_pcm_false_omits_objects_and_manifest_keys(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=False,
        pcm_transcoder=lambda data: pytest.fail("PCM transcoder must not run"),
    )
    request = make_request(tmp_path)
    add_phone_renditions(request, tmp_path)
    output.publish(request)

    state = publication_states(store)[0]
    assert "pcm" not in state["phone_audio"]["sermon"]
    assert "pcm" not in state["phone_audio"]["service"]
    assert not any(key.endswith(".pcm") for key in store.objects)
    item = json.loads(store.objects["phone/manifest.json"])["items"][0]
    assert "sermon_pcm_url" not in item
    assert "service_pcm_url" not in item


def test_republish_backfills_missing_phone_pcm_without_local_phone_files(tmp_path: Path) -> None:
    store = FakeS3()
    disabled = unchunked_output(store, **phone_options(), phone_stream_pcm=False)
    request = make_request(tmp_path)
    add_phone_renditions(request, tmp_path)
    disabled.publish(request)

    transcoded: list[bytes] = []

    def transcoder(data: bytes) -> bytes:
        transcoded.append(data)
        return fake_pcm_transcoder(data)

    enabled = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=True,
        pcm_transcoder=transcoder,
    )
    assert not enabled.publication_is_current(request.publication_key)
    republish = request.model_copy(update={"files": dict(request.files)})
    republish.files.pop("sermon_phone")
    republish.files.pop("service_phone")
    enabled.publish(republish)

    state = publication_states(store)[0]
    assert enabled.publication_is_current(request.publication_key)
    assert transcoded == [
        request.files["sermon_phone"].path.read_bytes(),
        request.files["service_phone"].path.read_bytes(),
    ]
    assert state["phone_audio"]["sermon"]["pcm"]["key"] in store.objects
    assert state["phone_audio"]["service"]["pcm"]["key"] in store.objects


def test_media_selection_change_requires_publish_reentry(tmp_path: Path) -> None:
    store = FakeS3()
    options = phone_options()
    original = unchunked_output(store, **options, phone_stream_pcm=False)
    request = make_request(tmp_path)
    add_phone_renditions(request, tmp_path)
    original.publish(request)

    changed_options = dict(options)
    changed_options["phone_sermon_rendition"] = "sermon_phone_v2"
    changed = unchunked_output(store, **changed_options, phone_stream_pcm=False)
    assert not changed.publication_is_current(request.publication_key)
    changed.rebuild()
    assert not changed.publication_is_current(request.publication_key)

    replacement = artifact(tmp_path / "sermon-phone-v2.mp3", b"replacement phone", 1_065_000)
    republish = request.model_copy(update={"files": dict(request.files)})
    republish.files["sermon_phone_v2"] = replacement
    changed.publish(republish)

    assert changed.publication_is_current(request.publication_key)
    state = publication_states(store)[0]
    assert state["phone_audio"]["sermon"]["sha256"] == replacement.sha256


def test_rebuild_backfills_missing_phone_pcm_from_archive_chunks(tmp_path: Path) -> None:
    store = FakeS3()
    disabled = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=False,
        pcm_transcoder=lambda data: pytest.fail("PCM transcoder must not run"),
    )
    request = make_request(tmp_path)
    add_phone_renditions(request, tmp_path)
    disabled.publish(request)
    assert not any(key.endswith(".pcm") for key in store.objects)
    state_key = next(key for key in store.objects if key.startswith("_meta/publications/"))
    legacy_state = json.loads(store.objects[state_key])
    legacy_state.pop("media_selection_hash")
    legacy_state.pop("pcm_generation_hash")
    store.objects[state_key] = json.dumps(legacy_state).encode()

    transcoded: list[bytes] = []

    def transcoder(data: bytes) -> bytes:
        transcoded.append(data)
        return fake_pcm_transcoder(data)

    enabled = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=True,
        pcm_transcoder=transcoder,
    )
    assert not enabled.publication_is_current(request.publication_key)
    enabled.rebuild()

    state = publication_states(store)[0]
    assert enabled.publication_is_current(request.publication_key)
    assert state["pcm_generation_hash"]
    expected_inputs = [
        request.files["sermon_phone"].path.read_bytes(),
        request.files["service_phone"].path.read_bytes(),
    ]
    assert transcoded == expected_inputs
    for slot in ("sermon", "service"):
        pcm = state["phone_audio"][slot]["pcm"]
        assert pcm["key"] in store.objects
    item = json.loads(store.objects["phone/manifest.json"])["items"][0]
    assert item["sermon_pcm_url"].endswith(".pcm")
    assert item["service_pcm_url"].endswith(".pcm")

    enabled.rebuild()
    assert transcoded == expected_inputs


def test_rebuild_does_not_overwrite_phone_state_changed_during_backfill(tmp_path: Path) -> None:
    store = FakeS3()
    disabled = unchunked_output(store, **phone_options(), phone_stream_pcm=False)
    request = make_request(tmp_path)
    add_phone_renditions(request, tmp_path)
    disabled.publish(request)
    state_key = next(key for key in store.objects if key.startswith("_meta/publications/"))
    mutated = False

    def transcoder(data: bytes) -> bytes:
        nonlocal mutated
        if not mutated:
            replacement = json.loads(store.objects[state_key])
            replacement["phone_audio"]["service"]["duration_ms"] = 123_456
            store.objects[state_key] = json.dumps(replacement).encode()
            mutated = True
        return fake_pcm_transcoder(data)

    enabled = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=True,
        pcm_transcoder=transcoder,
    )
    enabled.rebuild()

    final = json.loads(store.objects[state_key])
    assert final["phone_audio"]["service"]["duration_ms"] == 123_456
    assert "pcm" not in final["phone_audio"]["sermon"]


def test_rebuild_repairs_missing_phone_pcm_object(tmp_path: Path) -> None:
    store = FakeS3()
    transcoded: list[bytes] = []

    def transcoder(data: bytes) -> bytes:
        transcoded.append(data)
        return fake_pcm_transcoder(data)

    output = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=True,
        pcm_transcoder=transcoder,
    )
    request = make_request(tmp_path)
    add_phone_renditions(request, tmp_path)
    output.publish(request)
    state = publication_states(store)[0]
    pcm = state["phone_audio"]["sermon"]["pcm"]
    pcm_data = store.objects[pcm["key"]]
    del store.objects[pcm["key"]]
    assert not output.publication_is_current(request.publication_key)

    output.rebuild()

    assert store.objects[pcm["key"]] == pcm_data
    assert output.publication_is_current(request.publication_key)


def test_replacement_phone_artifact_bypasses_missing_old_chunk(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=True,
        pcm_transcoder=fake_pcm_transcoder,
    )
    request = make_request(tmp_path)
    add_phone_renditions(request, tmp_path)
    output.publish(request)
    initial_state = publication_states(store)[0]
    old_chunk_key = initial_state["phone_audio"]["sermon"]["chunks"][0]["key"]
    del store.objects[old_chunk_key]

    replacement = artifact(tmp_path / "replacement-sermon-phone.mp3", b"replacement", 1_065_000)
    republish = request.model_copy(update={"files": dict(request.files)})
    republish.files["sermon_phone"] = replacement
    republish.files.pop("service_phone")
    output.publish(republish)

    state = publication_states(store)[0]
    assert state["phone_audio"]["sermon"]["sha256"] == replacement.sha256
    assert output.publication_is_current(request.publication_key)


def test_republish_repairs_unconfigured_service_phone_pcm(tmp_path: Path) -> None:
    store = FakeS3()
    transcoded: list[bytes] = []

    def transcoder(data: bytes) -> bytes:
        transcoded.append(data)
        return fake_pcm_transcoder(data)

    initial = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=True,
        pcm_transcoder=transcoder,
    )
    request = make_request(tmp_path)
    add_phone_renditions(request, tmp_path)
    initial.publish(request)
    state = publication_states(store)[0]
    service_pcm = state["phone_audio"]["service"]["pcm"]
    pcm_data = store.objects[service_pcm["key"]]
    del store.objects[service_pcm["key"]]
    transcoded.clear()

    options = phone_options()
    options["phone_service_rendition"] = None
    republisher = unchunked_output(
        store,
        **options,
        phone_stream_pcm=True,
        pcm_transcoder=transcoder,
    )
    republish = request.model_copy(update={"files": dict(request.files)})
    republish.files.pop("sermon_phone")
    republish.files.pop("service_phone")
    republisher.publish(republish)

    state = publication_states(store)[0]
    assert store.objects[service_pcm["key"]] == pcm_data
    assert transcoded == [request.files["service_phone"].path.read_bytes()]
    assert republisher.publication_is_current(request.publication_key)


def test_rebuild_pcm_backfill_continues_after_missing_chunk(tmp_path: Path) -> None:
    store = FakeS3()
    disabled = unchunked_output(store, **phone_options(), phone_stream_pcm=False)
    first = make_request(tmp_path, key="georg:test:service-1:archive", title="First")
    add_phone_renditions(first, tmp_path)
    disabled.publish(first)
    second = make_request(
        tmp_path,
        key="georg:test:service-2:archive",
        title="Second",
        service_date=date(2026, 11, 2),
    )
    add_phone_renditions(
        second,
        tmp_path,
        sermon=b"second sermon phone rendition",
        service=b"second service phone rendition",
    )
    disabled.publish(second)

    first_state = next(
        state
        for state in publication_states(store)
        if state["publication_key"] == first.publication_key
    )
    missing_key = first_state["phone_audio"]["sermon"]["chunks"][0]["key"]
    del store.objects[missing_key]

    enabled = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=True,
        pcm_transcoder=fake_pcm_transcoder,
    )
    enabled.rebuild()

    states = {state["publication_key"]: state for state in publication_states(store)}
    assert "pcm" not in states[first.publication_key]["phone_audio"]["sermon"]
    assert states[second.publication_key]["phone_audio"]["sermon"]["pcm"]["key"] in store.objects
    assert states[second.publication_key]["phone_audio"]["service"]["pcm"]["key"] in store.objects


def test_rebuild_backfill_transcodes_ordered_chunks_independently(tmp_path: Path) -> None:
    store = FakeS3()
    options = phone_options()
    options["phone_service_rendition"] = None
    disabled = make_output(
        store,
        **options,
        phone_stream_pcm=False,
        phone_chunk_max_seconds=1,
        phone_chunk_max_bytes=10**12,
    )
    request = make_request(tmp_path)
    request.files["sermon_phone"] = generated_artifact(tmp_path / "sermon-phone.mp3", 2.4)
    disabled.publish(request)
    initial_state = publication_states(store)[0]
    chunks = initial_state["phone_audio"]["sermon"]["chunks"]
    assert len(chunks) > 1

    transcoded: list[bytes] = []

    def transcoder(data: bytes) -> bytes:
        pcm_part = bytes([len(transcoded)]) * 640
        transcoded.append(data)
        return pcm_part

    enabled = make_output(
        store,
        **options,
        phone_stream_pcm=True,
        pcm_transcoder=transcoder,
        phone_chunk_max_seconds=1,
        phone_chunk_max_bytes=10**12,
    )
    enabled.rebuild()

    expected_sources = [store.objects[chunk["key"]] for chunk in chunks]
    assert transcoded == expected_sources
    state = publication_states(store)[0]
    pcm = state["phone_audio"]["sermon"]["pcm"]
    expected_pcm = b"".join(bytes([index]) * 640 for index in range(len(chunks)))
    assert store.objects[pcm["key"]] == expected_pcm


def test_legacy_phone_import_generates_pcm_when_enabled(tmp_path: Path) -> None:
    store = FakeS3()
    output = unchunked_output(
        store,
        **phone_options(),
        phone_stream_pcm=True,
        pcm_transcoder=fake_pcm_transcoder,
        duration_prober=lambda data, suffix: 3_000,
    )
    legacy = tmp_path / "legacy-service.mp3"
    legacy.write_bytes(b"legacy service audio")
    result = output.import_phone_service_files([(date(2026, 12, 20), legacy)])

    assert result.files == 1
    state = publication_states(store)[0]
    pcm = state["phone_audio"]["service"]["pcm"]
    assert pcm["key"] in store.objects
    item = json.loads(store.objects["phone/manifest.json"])["items"][0]
    assert item["service_pcm_url"] == f"https://sermons.example.org/{pcm['key']}"
    assert "sermon_pcm_url" not in item


def test_default_ffmpeg_pcm_transcoder_produces_16khz_mono_s16le(tmp_path: Path) -> None:
    source = tmp_path / "tone.mp3"
    generated_mp3(source, duration_s=0.25)
    pcm_path = tmp_path / "tone.pcm"
    ffmpeg.transcode_pcm_s16le_16k(source, pcm_path)
    data = pcm_path.read_bytes()
    assert len(data) > 640
    assert len(data) % 2 == 0
    assert len(data) / 32_000 == pytest.approx(0.25, abs=0.04)
