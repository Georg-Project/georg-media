# SPDX-License-Identifier: AGPL-3.0-only
"""Offline deterministic tests for the static_archive output (ADR 0006 PR 1)."""

import hashlib
import json
import re
import struct
import zlib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from georg.core.config import OutputConfig
from georg.core.contracts import OutputTarget
from georg.core.errors import ConfigError, ModuleError
from georg.core.types import ArtifactRef, PublicationRequest, SermonMetadata
from georg.modules.outputs.static_archive import StaticArchiveOutput, render
from georg.modules.outputs.static_archive.options import (
    StaticArchiveOptions,
    contrast_ratio,
    theme_warnings,
)
from georg.modules.outputs.static_archive.output import ExternalSermonImport
from georg.modules.outputs.static_archive.storage import is_managed_archive_key
from georg.modules.outputs.static_archive.theme import is_light_transparent_png

NOW = datetime(2026, 11, 2, 12, 0, 0, tzinfo=UTC)


class PutError(Exception):
    pass


@dataclass
class FakeS3:
    """In-memory S3-compatible object store with failure injection."""

    objects: dict[str, bytes] = field(default_factory=dict)
    cache_control: dict[str, str] = field(default_factory=dict)
    content_types: dict[str, str] = field(default_factory=dict)
    content_dispositions: dict[str, str] = field(default_factory=dict)
    hashes: dict[str, str] = field(default_factory=dict)
    puts: list[str] = field(default_factory=list)
    heads: list[str] = field(default_factory=list)
    deletes: list[str] = field(default_factory=list)
    fail_on_put: int | None = None
    fail_on_put_key: str | None = None
    _put_count: int = 0

    def put(self, key: str, data: bytes, *, content_type: str, cache_control: str) -> None:
        self._put_count += 1
        if self.fail_on_put is not None and self._put_count == self.fail_on_put:
            self.fail_on_put = None  # fail once, then recover
            raise PutError(f"injected failure on put {self._put_count}")
        if self.fail_on_put_key == key:
            self.fail_on_put_key = None  # fail once, then recover
            raise PutError(f"injected failure on put key {key}")
        self.puts.append(key)
        self.objects[key] = data
        self.cache_control[key] = cache_control
        self.content_types[key] = content_type
        self.hashes[key] = hashlib.sha256(data).hexdigest()

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        content_type: str,
        cache_control: str,
        content_disposition: str | None = None,
    ) -> None:
        if content_disposition is not None:
            self.content_dispositions[key] = content_disposition
        chunks = []
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                chunks.append(chunk)
        self.put(
            key,
            b"".join(chunks),
            content_type=content_type,
            cache_control=cache_control,
        )

    def get(self, key: str) -> bytes | None:
        return self.objects.get(key)

    def head(self, key: str) -> Any:
        self.heads.append(key)
        if key not in self.objects:
            return None
        from georg.modules.outputs.static_archive.storage import StoredObject

        return StoredObject(key=key, size=len(self.objects[key]), sha256=self.hashes.get(key))

    def list_keys(self, prefix: str, max_keys: int | None = None) -> list[str]:
        keys = sorted(k for k in self.objects if k.startswith(prefix))
        return keys[:max_keys] if max_keys is not None else keys

    def delete(self, key: str) -> None:
        self.deletes.append(key)
        self.objects.pop(key, None)
        self.cache_control.pop(key, None)
        self.content_types.pop(key, None)
        self.content_dispositions.pop(key, None)
        self.hashes.pop(key, None)


@dataclass
class FakeInvalidator:
    batches: list[tuple[str, list[str]]] = field(default_factory=list)

    def create_invalidation(self, distribution_id: str, paths: list[str]) -> str:
        self.batches.append((distribution_id, list(paths)))
        return f"inv-{len(self.batches)}"


def fixed_clock() -> datetime:
    return NOW


def make_output(
    store: FakeS3,
    invalidator: FakeInvalidator | None = None,
    name: str = "archive",
    http_get: Any = None,
    duration_prober: Any = None,
    pcm_transcoder: Any = None,
    phone_chunk_max_seconds: int = 300,
    phone_chunk_max_bytes: int = 8 * 1024 * 1024,
    **options: Any,
) -> StaticArchiveOutput:
    opts = {
        "bucket": "sermons-bucket",
        "region": "us-east-2",
        "base_url": "https://sermons.example.org",
        "church_name": "Example Church",
        "archive_title": "Sermon Archive",
        "accent": "#354f8c",
        **options,
    }
    if http_get is None:

        def offline_http_get(
            url: str, headers: dict[str, str], timeout: float
        ) -> tuple[int, dict[str, str], bytes]:
            raise OSError("public HTTP probe disabled for the injected fake store")

        http_get = offline_http_get
    config = OutputConfig(
        name=name, type="static_archive", options=opts, renditions=("sermon",), transcript=True
    )
    return StaticArchiveOutput(
        config,
        store=store,
        invalidator=invalidator,
        clock=fixed_clock,
        http_get=http_get,
        duration_prober=duration_prober,
        pcm_transcoder=pcm_transcoder,
        phone_chunk_max_seconds=phone_chunk_max_seconds,
        phone_chunk_max_bytes=phone_chunk_max_bytes,
    )


AUDIO = b"ID3\x04\x00\x00\x00\x00\x00\x00fake sermon audio bytes for tests"


def png_chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def make_rgba_logo_png(*, transparent: bool, light: bool, idat_padding: int = 0) -> bytes:
    width, height = 10, 2
    color = b"\xff\xff\xff" if light else b"\x10\x20\x30"
    rows = []
    for _y in range(height):
        row = bytearray(b"\x00")
        for x in range(width):
            alpha = 0 if transparent and x < 2 else 255
            row += color + bytes((alpha,))
        rows.append(bytes(row))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", zlib.compress(b"".join(rows)) + b"\x00" * idat_padding)
        + png_chunk(b"IEND", b"")
    )


def make_indexed_light_transparent_png() -> bytes:
    width, height = 10, 2
    rows = []
    for _y in range(height):
        rows.append(b"\x00" + b"\x00\x00" + b"\x01" * (width - 2))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"PLTE", b"\xff\xff\xff\xff\xff\xff")
        + png_chunk(b"tRNS", b"\x00\xff")
        + png_chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + png_chunk(b"IEND", b"")
    )


def make_request(
    tmp_path: Path,
    *,
    key: str = "georg:test:service-1:archive",
    audio: bytes = AUDIO,
    title: str = "Great Expectations",
    preacher: str = "Jane Doe",
    transcript: str = "We read from the Gospel today.\n\nThe crowd listened.",
    service_date: date = date(2026, 11, 1),
    scripture: tuple[str, ...] = ("John 3:16-17",),
    occasion: str | None = None,
    topics: tuple[str, ...] = (),
    skip: frozenset[str] = frozenset(),
) -> PublicationRequest:
    path = tmp_path / f"sermon-{key.split(':')[-2]}.mp3"
    path.write_bytes(audio)
    artifact = ArtifactRef(
        path=path,
        sha256=hashlib.sha256(audio).hexdigest(),
        size=len(audio),
        mime="audio/mpeg",
        duration_ms=1_800_000,
    )
    return PublicationRequest(
        publication_key=key,
        service_date=service_date,
        metadata=SermonMetadata(
            title=title,
            preacher=preacher,
            service_date=service_date,
            scripture=scripture,
            series="Advent",
            occasion=occasion,
            summary="A sermon about hope.",
            extra={"topics": topics} if topics else {},
        ),
        transcript_markdown=transcript,
        files={"sermon": artifact},
        skip=skip,
    )


def publish_one(store: FakeS3, tmp_path: Path, **kwargs: Any) -> StaticArchiveOutput:
    output = make_output(store, **kwargs)
    output.publish(make_request(tmp_path))
    return output


def with_archive_video(request: PublicationRequest, tmp_path: Path) -> PublicationRequest:
    video = b"fake permanent archive video bytes" * 100
    path = tmp_path / "archive-video.mp4"
    path.write_bytes(video)
    request.files["archive_video"] = ArtifactRef(
        path=path,
        sha256=hashlib.sha256(video).hexdigest(),
        size=len(video),
        mime="video/mp4",
        duration_ms=1_800_000,
    )
    return request


def test_publish_service_share_streams_private_attachment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeS3()
    output = make_output(store)
    mp4 = tmp_path / "service.mp4"
    payload = b"synthetic private service mp4" * 100
    mp4.write_bytes(payload)
    bits: list[int] = []

    def token_urlsafe(nbytes: int) -> str:
        bits.append(nbytes)
        return "test-token"

    monkeypatch.setattr(
        "georg.modules.outputs.static_archive.output.secrets.token_urlsafe", token_urlsafe
    )
    relative_key, url = output.publish_service_share(mp4, "Funeral Service.MP4")

    assert bits == [32]
    assert relative_key == "share/test-token/Funeral-Service.mp4"
    assert url == "https://sermons.example.org/share/test-token/Funeral-Service.mp4"
    assert store.objects[relative_key] == payload
    assert store.content_types[relative_key] == "video/mp4"
    assert store.cache_control[relative_key] == "private, no-store"
    assert store.content_dispositions[relative_key] == 'attachment; filename="Funeral-Service.mp4"'
    assert store.objects["robots.txt"] == b"User-agent: *\nDisallow: /_meta/\nDisallow: /share/\n"


def test_service_share_survives_rebuild_and_stays_out_of_public_indexes(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))
    mp4 = tmp_path / "private.mp4"
    mp4.write_bytes(b"private service video")
    relative_key, _url = output.publish_service_share(mp4, "private.mp4", token="secret-token")
    manifest_key = "_meta/build.json"
    manifest = json.loads(store.objects[manifest_key])
    # Defense in depth: even a drifted manifest must never make convergence delete shares.
    manifest["objects"][relative_key] = "stale"
    store.objects[manifest_key] = json.dumps(manifest, sort_keys=True).encode()

    output.publish(make_request(tmp_path))
    assert relative_key in store.objects
    output.rebuild()

    assert relative_key in store.objects
    assert relative_key not in store.deletes
    assert b"Disallow: /share/\n" in store.objects["robots.txt"]
    for discovery_key in (
        "index.html",
        "catalog.json",
        "latest.json",
        "sitemap.xml",
        "search/index.json",
        "feed.xml",
    ):
        assert b"secret-token" not in store.objects[discovery_key]


def test_revoke_service_share_deletes_only_valid_share_keys(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    mp4 = tmp_path / "private.mp4"
    mp4.write_bytes(b"private service video")
    relative_key, _url = output.publish_service_share(mp4, "private.mp4", token="revoke-token")

    output.revoke_service_share(relative_key)

    assert relative_key not in store.objects
    assert store.deletes == [relative_key]
    for invalid in (
        "sermons/2026/example/index.html",
        "share/../secret.mp4",
        "/share/token/file.mp4",
        "share//file.mp4",
    ):
        with pytest.raises(ValueError, match="invalid private share key"):
            output.revoke_service_share(invalid)


def test_sermon_video_disabled_ignores_video_rendition(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    assert output.renditions == frozenset({"sermon"})
    output.publish(with_archive_video(make_request(tmp_path), tmp_path))

    assert not any(key.startswith("assets/video/") for key in store.objects)
    state_key = next(key for key in store.objects if key.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert "video" not in state
    html = store.objects[state["canonical_path"] + "index.html"].decode()
    assert "<video" not in html
    latest = json.loads(store.objects["latest.json"])
    assert latest["sermon"]["video_url"] is None
    assert latest["sermon"]["video"] is None


def test_sermon_video_publish_latest_tracking_and_idempotent_upload(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store, include_sermon_video=True)
    assert output.renditions == frozenset({"sermon", "archive_video"})
    assert output.required_renditions == frozenset({"sermon"})
    request = with_archive_video(make_request(tmp_path), tmp_path)
    artifact = request.files["archive_video"]
    output.publish(request)

    video_key = f"assets/video/{artifact.sha256}.mp4"
    assert store.objects[video_key] == artifact.path.read_bytes()
    assert store.content_types[video_key] == "video/mp4"
    assert store.cache_control[video_key] == "public, max-age=31536000, immutable"
    assert store.puts.count(video_key) == 1

    state_key = next(key for key in store.objects if key.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert state["video"] == {
        "key": video_key,
        "sha256": artifact.sha256,
        "size_bytes": artifact.size,
        "mime": "video/mp4",
    }
    html = store.objects[state["canonical_path"] + "index.html"].decode()
    assert '<video class="video-player" controls preload="metadata" playsinline' in html
    assert 'data-georg-sermon-key="georg:test:service-1:archive"' in html
    assert 'data-georg-sermon-title="Great Expectations"' in html
    assert 'data-georg-sermon-date="2026-11-01"' in html
    assert 'data-georg-source="archive"' in html
    assert "<audio" in html
    latest = json.loads(store.objects["latest.json"])
    expected_url = f"https://sermons.example.org/{video_key}"
    assert latest["sermon"]["video_url"] == expected_url
    assert latest["sermon"]["video"] == {
        "url": expected_url,
        "sha256": artifact.sha256,
        "size_bytes": artifact.size,
        "mime": "video/mp4",
    }
    assert "Watch video" in store.objects["embed/latest.js"].decode()
    assert "<video" not in store.objects["embed/latest.js"].decode().lower()

    output.publish(with_archive_video(make_request(tmp_path), tmp_path))
    assert store.puts.count(video_key) == 1


def test_republish_without_video_replaces_stale_video_state(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store, include_sermon_video=True)
    output.publish(with_archive_video(make_request(tmp_path), tmp_path))
    output.publish(make_request(tmp_path))

    state_key = next(key for key in store.objects if key.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert "video" not in state
    assert "<video" not in store.objects[state["canonical_path"] + "index.html"].decode()
    assert json.loads(store.objects["latest.json"])["sermon"]["video_url"] is None


def test_archive_video_dimensions_must_be_even() -> None:
    from pydantic import ValidationError

    base = {
        "bucket": "archive",
        "base_url": "https://sermons.example.org",
        "church_name": "Example Church",
        "archive_title": "Example Church Sermons",
        "accent": "#354f8c",
    }
    with pytest.raises(ValidationError, match="multiple of 2"):
        StaticArchiveOptions.model_validate({**base, "video_width": 1279})
    with pytest.raises(ValidationError, match="multiple of 2"):
        StaticArchiveOptions.model_validate({**base, "video_height": 721})


def test_phone_renditions_can_combine_with_sermon_video() -> None:
    store = FakeS3()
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
            "include_sermon_video": True,
            "phone_sermon_rendition": "sermon_phone",
        },
        renditions=("sermon", "sermon_phone"),
    )
    output = StaticArchiveOutput(config, store=store, clock=fixed_clock)
    assert output.renditions == frozenset({"sermon", "sermon_phone", "archive_video"})
    assert output.required_renditions == frozenset({"sermon"})


def test_sermon_video_enabled_without_video_artifact_publishes_audio_only(
    tmp_path: Path,
) -> None:
    store = FakeS3()
    output = make_output(store, include_sermon_video=True)
    output.publish(make_request(tmp_path))

    assert not any(key.startswith("assets/video/") for key in store.objects)
    state_key = next(key for key in store.objects if key.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert "video" not in state
    assert "<video" not in store.objects[state["canonical_path"] + "index.html"].decode()
    assert json.loads(store.objects["latest.json"])["sermon"]["video_url"] is None


def test_same_day_same_title_sermons_publish_to_distinct_pages(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    first = output.publish(
        make_request(tmp_path, key="georg:test:sermon-1:archive", title="Good Friday")
    )
    second = output.publish(
        make_request(tmp_path, key="georg:test:sermon-2:archive", title="Good Friday")
    )

    assert first.url != second.url
    assert first.url is not None and second.url is not None
    states = [
        json.loads(store.objects[key])
        for key in store.objects
        if key.startswith("_meta/publications/")
    ]
    assert {state["publication_key"] for state in states} == {
        "georg:test:sermon-1:archive",
        "georg:test:sermon-2:archive",
    }
    paths = {state["canonical_path"] for state in states}
    assert len(paths) == 2
    assert all(path + "index.html" in store.objects for path in paths)
    assert any(render.short_hash("georg:test:sermon-2:archive", 6) in path for path in paths)


def test_protocol_compliance(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    assert isinstance(output, OutputTarget)
    assert output.renditions == frozenset({"sermon"})
    assert output.wants_transcript is True


def test_initial_publish(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    ref = output.publish(make_request(tmp_path))
    assert ref.url is not None and ref.url.startswith("https://sermons.example.org/sermons/2026/")

    keys = set(store.objects)
    audio_rel = f"assets/media/{hashlib.sha256(AUDIO).hexdigest()}.mp3"
    assert audio_rel in keys
    assert store.cache_control[audio_rel] == "public, max-age=31536000, immutable"
    assert "index.html" in keys
    assert "feed.xml" in keys
    assert "catalog.json" in keys
    assert "sitemap.xml" in keys
    assert "robots.txt" in keys
    assert "search/index.json" in keys
    assert "search/index.html" in keys
    assert any(k.startswith("assets/theme/theme-") for k in keys)
    assert any(k.startswith("assets/search/search-") and k.endswith(".js") for k in keys)
    assert any(k.startswith("assets/search/") and k.endswith(".json") for k in keys)
    assert "_meta/build.json" in keys

    state_key = next(k for k in keys if k.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert state["state"] == "published"
    assert state["slug"].startswith("2026-11-01-great-expectations")
    assert state["canonical_path"] == f"sermons/2026/{state['slug']}/"
    assert state["audio"]["sha256"] == hashlib.sha256(AUDIO).hexdigest()
    assert "approver" not in json.dumps(state)

    page = store.objects[state["canonical_path"] + "index.html"].decode()
    assert "Great Expectations" in page
    assert "<audio" in page and "controls" in page
    assert "John 3:16-17" in page
    assert "We read from the Gospel today." in page
    assert 'style="' not in page  # no inline styles


def test_idempotent_republish(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    request = make_request(tmp_path)
    output.publish(request)
    snapshot = dict(store.objects)
    audio_puts = [k for k in store.puts if k.startswith("assets/media/")]
    assert len(audio_puts) == 1

    output.publish(request)
    assert dict(store.objects) == snapshot
    audio_puts = [k for k in store.puts if k.startswith("assets/media/")]
    assert len(audio_puts) == 1  # no duplicate immutable audio upload


def test_crash_convergence(tmp_path: Path) -> None:
    clean = FakeS3()
    make_output(clean).publish(make_request(tmp_path))

    for fail_at in (1, 2, 3, 5, 8):
        crashed = FakeS3()
        output = make_output(crashed)
        crashed.fail_on_put = fail_at
        with pytest.raises(PutError):
            output.publish(make_request(tmp_path))
        # Retry after the crash converges to the same final object set.
        output.publish(make_request(tmp_path))
        assert crashed.objects == clean.objects, f"fail_at={fail_at}"


def test_metadata_update_stable_slug(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    first = output.publish(make_request(tmp_path))
    audio_put_count = len([k for k in store.puts if k.startswith("assets/media/")])

    updated = make_request(tmp_path, title="Completely Different Title")
    second = output.publish(updated)
    assert second.url == first.url  # stable slug survives title edits
    assert len([k for k in store.puts if k.startswith("assets/media/")]) == audio_put_count

    state_key = next(k for k in store.objects if k.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert state["metadata"]["title"] == "Completely Different Title"
    assert state["first_published_at"] == NOW.isoformat()


def test_prefix_isolation(tmp_path: Path) -> None:
    store = FakeS3()
    inv_a, inv_b = FakeInvalidator(), FakeInvalidator()
    out_a = make_output(
        store,
        inv_a,
        prefix="church-a/",
        cloudfront_distribution_id="DISTA",
        name="arch-a",
    )
    out_b = make_output(
        store,
        inv_b,
        prefix="church-b/",
        cloudfront_distribution_id="DISTB",
        name="arch-b",
    )
    out_a.publish(make_request(tmp_path, key="georg:test:service-1:arch-a"))
    out_b.publish(make_request(tmp_path, key="georg:test:service-1:arch-b", title="Other"))

    keys_a = {k for k in store.objects if k.startswith("church-a/")}
    keys_b = {k for k in store.objects if k.startswith("church-b/")}
    assert keys_a and keys_b
    assert not keys_a & keys_b
    unprefixed = {k for k in store.objects if not k.startswith(("church-a/", "church-b/"))}
    assert not unprefixed

    # Each output catalogs only its own publications.
    catalog_a = json.loads(store.objects["church-a/catalog.json"])
    catalog_b = json.loads(store.objects["church-b/catalog.json"])
    assert len(catalog_a["sermons"]) == 1
    assert len(catalog_b["sermons"]) == 1
    assert catalog_a["sermons"][0]["title"] != catalog_b["sermons"][0]["title"]

    # B's scan cannot see A's state objects.
    states_b = out_b._scan_states()
    assert all(s["publication_key"].endswith("arch-b") for s in states_b)

    # Invalidations are distribution-scoped and never cross prefixes.
    assert all(dist == "DISTA" for dist, _ in inv_a.batches)
    assert all(dist == "DISTB" for dist, _ in inv_b.batches)


def test_determinism(tmp_path: Path) -> None:
    one, two = FakeS3(), FakeS3()
    make_output(one).publish(make_request(tmp_path))
    make_output(two).publish(make_request(tmp_path))
    assert one.objects == two.objects


def test_html_escaping_and_url_sanitization(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    hostile = make_request(
        tmp_path,
        title='<script>alert("xss")</script>',
        preacher="<img src=x onerror=alert(1)>",
        transcript=(
            "Hello <script>alert(1)</script> world.\n\n"
            "A [link](javascript:alert(1)) and [ok](https://example.org/x)."
        ),
        scripture=("<b>John</b> 3:16",),
    )
    output.publish(hostile)
    page_key = next(k for k in store.objects if k.startswith("sermons/"))
    page = store.objects[page_key].decode()
    assert "<script>" not in page
    assert "onerror" not in page.replace("onerror=", "") or "<img src=x" not in page
    assert "&lt;script&gt;" in page
    assert "javascript:alert" not in page  # unsafe link dropped entirely
    assert 'href="https://example.org/x"' in page

    catalog = json.loads(store.objects["catalog.json"])
    assert catalog["sermons"][0]["title"] == '<script>alert("xss")</script>'  # JSON raw is fine


def test_rebuild_without_audio(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))
    snapshot = dict(store.objects)
    store.puts.clear()

    # Local audio file is gone (retention cleanup); rebuild must not need it.
    for path in tmp_path.iterdir():
        path.unlink()
    output.rebuild()
    assert not [k for k in store.puts if k.startswith("assets/media/")]
    assert store.objects == snapshot


def test_publish_with_complete_manifest_skips_unchanged_objects_and_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, key="georg:test:service-1:archive"))
    first_manifest = json.loads(store.objects["_meta/build.json"])
    first_objects = set(first_manifest["objects"])
    old_sermon = next(key for key in first_objects if key.startswith("sermons/"))
    old_preacher = "preachers/jane-doe/index.html"
    theme = next(key for key in first_objects if key.startswith("assets/theme/"))
    assert old_preacher in first_objects

    scans = 0
    original_scan = output._scan_states

    def counting_scan() -> list[dict[str, Any]]:
        nonlocal scans
        scans += 1
        return original_scan()

    monkeypatch.setattr(output, "_scan_states", counting_scan)
    store.puts.clear()
    store.heads.clear()
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:service-2:archive",
            audio=AUDIO + b"second sermon",
            title="Second sermon",
            preacher="John Smith",
            service_date=date(2026, 11, 8),
        )
    )

    assert scans == 1
    for unchanged in (old_sermon, old_preacher, theme):
        assert unchanged not in store.puts
        assert unchanged not in store.heads
    assert any(key.startswith("assets/media/") for key in store.heads)  # new audio probe only


def test_publish_with_incomplete_manifest_verifies_unchanged_objects(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    request = make_request(tmp_path)
    output.publish(request)
    manifest_key = "_meta/build.json"
    manifest = json.loads(store.objects[manifest_key])
    manifest["complete"] = False
    store.objects[manifest_key] = json.dumps(manifest, sort_keys=True).encode()
    sermon = next(key for key in manifest["objects"] if key.startswith("sermons/"))
    theme = next(key for key in manifest["objects"] if key.startswith("assets/theme/"))

    store.puts.clear()
    store.heads.clear()
    output.publish(request)

    assert sermon in store.heads
    assert theme in store.heads
    assert sermon not in store.puts
    assert theme not in store.puts


def test_rebuild_verifies_and_repairs_missing_or_drifted_objects(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))
    manifest = json.loads(store.objects["_meta/build.json"])
    sermon = next(key for key in manifest["objects"] if key.startswith("sermons/"))
    theme = next(key for key in manifest["objects"] if key.startswith("assets/theme/"))
    missing = next(key for key in manifest["objects"] if key.startswith("assets/search/"))
    original_sermon = store.objects[sermon]
    original_theme = store.objects[theme]
    original_missing = store.objects[missing]
    store.objects[sermon] = original_sermon.replace(b"Great Expectations", b"Drifted Expectations")
    store.hashes[sermon] = hashlib.sha256(store.objects[sermon]).hexdigest()
    replacement_byte = b"X" if original_theme[:1] != b"X" else b"Y"
    store.objects[theme] = replacement_byte + original_theme[1:]
    store.hashes[theme] = hashlib.sha256(store.objects[theme]).hexdigest()
    del store.objects[missing]

    store.puts.clear()
    store.heads.clear()
    output.rebuild()

    assert sermon in store.heads
    assert theme in store.heads
    assert sermon in store.puts
    assert theme in store.puts
    assert missing in store.puts
    assert store.objects[sermon] == original_sermon
    assert store.objects[theme] == original_theme
    assert store.objects[missing] == original_missing


def test_build_site_uploads_assets_before_html(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))
    site_puts = [key for key in store.puts if not key.startswith(("_meta/", "assets/media/"))]
    theme_index = next(
        index for index, key in enumerate(site_puts) if key.startswith("assets/theme/")
    )
    sermon_index = next(index for index, key in enumerate(site_puts) if key.startswith("sermons/"))
    home_index = site_puts.index("index.html")
    assert theme_index < sermon_index < home_index


def test_unpublish_tombstone(tmp_path: Path) -> None:
    store = FakeS3()
    invalidator = FakeInvalidator()
    output = make_output(store, invalidator, cloudfront_distribution_id="DIST")
    ref = output.publish(make_request(tmp_path))
    assert ref.url

    output.unpublish("georg:test:service-1:archive")

    state_key = next(k for k in store.objects if k.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert state["state"] == "withdrawn"
    assert "transcript_markdown" not in state
    assert "audio" not in state
    assert state["slug"]  # stable key retained for a later re-publish

    # Audio object deleted.
    audio_rel = f"assets/media/{hashlib.sha256(AUDIO).hexdigest()}.mp3"
    assert audio_rel not in store.objects

    # Discovery files no longer mention the sermon.
    catalog = json.loads(store.objects["catalog.json"])
    assert catalog["sermons"] == []
    feed = store.objects["feed.xml"].decode()
    assert "Great Expectations" not in feed
    manifest = json.loads(store.objects["search/index.json"])
    assert manifest["documents"] == 0
    home = store.objects["index.html"].decode()
    assert "Great Expectations" not in home

    # The sermon page is now a noindex tombstone.
    page = store.objects[state["canonical_path"] + "index.html"].decode()
    assert "no longer available" in page
    assert "noindex" in page
    assert "<audio" not in page

    # find_existing still resolves both published and tombstoned keys.
    assert output.find_existing("georg:test:service-1:archive") is not None

    # Idempotent retry.
    output.unpublish("georg:test:service-1:archive")

    # Re-publish reuses the same stable URL.
    again = output.publish(make_request(tmp_path))
    assert again.url == ref.url
    state = json.loads(store.objects[state_key])
    assert state["state"] == "published"


def test_unpublish_unknown_key(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    with pytest.raises(ModuleError):
        output.unpublish("georg:test:nothing:archive")


def test_invalidation_excludes_immutable(tmp_path: Path) -> None:
    store = FakeS3()
    invalidator = FakeInvalidator()
    output = make_output(store, invalidator, cloudfront_distribution_id="DIST123")
    output.publish(make_request(tmp_path))
    assert invalidator.batches
    all_paths = [p for _, paths in invalidator.batches for p in paths]
    assert all(not p.startswith("/assets/") for p in all_paths)
    assert all(not p.startswith("/_meta/") for p in all_paths)
    # Both directory and index.html forms are invalidated for sermon pages.
    sermon_paths = [p for p in all_paths if p.startswith("/sermons/")]
    assert any(p.endswith("/") for p in sermon_paths)
    assert any(p.endswith("index.html") for p in sermon_paths)
    assert "/" in all_paths

    # Idempotent re-publish changes nothing, so no new invalidation.
    count = len(invalidator.batches)
    output.publish(make_request(tmp_path))
    assert len(invalidator.batches) == count


def test_no_invalidation_without_distribution(tmp_path: Path) -> None:
    store = FakeS3()
    invalidator = FakeInvalidator()
    output = make_output(store, invalidator)
    output.publish(make_request(tmp_path))
    assert invalidator.batches == []


def test_skip_fields_not_resurrected(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, title="Edited On Site"))
    request = make_request(tmp_path, title="Georg Title", skip=frozenset({"title"}))
    # Simulate the reviewer editing the title at the target: prior state holds the
    # published value; skip must keep it rather than overwriting.
    output.publish(request)
    state_key = next(k for k in store.objects if k.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert state["metadata"]["title"] == "Edited On Site"


def test_wcag_contrast_validation() -> None:
    base = {
        "bucket": "b",
        "base_url": "https://sermons.example.org",
        "church_name": "C",
        "archive_title": "A",
        "accent": "#354f8c",
    }
    # Body text nearly identical to background fails hard.
    import pydantic

    with pytest.raises((ValueError, pydantic.ValidationError)):
        StaticArchiveOptions.model_validate({**base, "text": "#fffffe", "background": "#ffffff"})
    # Bad hex values rejected.
    with pytest.raises((ValueError, pydantic.ValidationError)):
        StaticArchiveOptions.model_validate({**base, "accent": "red"})
    with pytest.raises((ValueError, pydantic.ValidationError)):
        StaticArchiveOptions.model_validate({**base, "accent": "#12345"})
    # Borderline muted text produces warnings, not rejection.
    options = StaticArchiveOptions.model_validate({**base, "muted_text": "#aaaaaa"})
    warnings = theme_warnings(options)
    assert any("muted_text" in w for w in warnings)
    assert contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0)


def test_config_validation(tmp_path: Path) -> None:
    store = FakeS3()
    with pytest.raises(ConfigError):
        make_output(store, base_url="http://insecure.example.org")
    # https enforced unless explicitly allowed for local tests
    make_output(store, base_url="http://localhost:8000", allow_insecure_base_url=True)
    # access_key mode requires both credentials
    with pytest.raises(ConfigError):
        make_output(store, auth_mode="access_key", access_key_id="AKID")
    # wrong rendition rejected
    config = OutputConfig(
        name="x",
        type="static_archive",
        options={
            "bucket": "b",
            "base_url": "https://s.example.org",
            "church_name": "C",
            "archive_title": "A",
            "accent": "#354f8c",
        },
        renditions=("service_hq",),
    )
    with pytest.raises(ConfigError):
        StaticArchiveOutput(config, store=store, clock=fixed_clock)


def test_theme_css_deterministic_and_external(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store, font_preset="classic_pairing")
    output.publish(make_request(tmp_path))
    theme_key = next(k for k in store.objects if k.startswith("assets/theme/"))
    css = store.objects[theme_key].decode()
    assert ":root" in css
    assert "--accent: #354f8c" in css
    assert "Georgia" in css  # classic pairing uses serif headings
    assert store.cache_control[theme_key] == "public, max-age=31536000, immutable"
    page_key = next(k for k in store.objects if k.startswith("sermons/"))
    page = store.objects[page_key].decode()
    assert theme_key in page
    assert "<style" not in page


def test_png_inspection_ignores_trailing_idat_padding() -> None:
    logo = make_rgba_logo_png(transparent=True, light=True, idat_padding=8)
    assert is_light_transparent_png(logo)


def test_png_inspection_rejects_overinflated_image_data() -> None:
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    malicious = (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", zlib.compress(b"\x00" + b"\xff\xff\xff\xff" * 25))
        + png_chunk(b"IEND", b"")
    )
    assert not is_light_transparent_png(malicious)


@pytest.mark.parametrize(
    "logo_bytes",
    [
        make_rgba_logo_png(transparent=True, light=True),
        make_indexed_light_transparent_png(),
    ],
)
def test_light_transparent_logo_triggers_dark_header(tmp_path: Path, logo_bytes: bytes) -> None:
    assert is_light_transparent_png(logo_bytes)
    logo_path = tmp_path / "logo.png"
    logo_path.write_bytes(logo_bytes)
    store = FakeS3()
    output = make_output(store, logo_path=str(logo_path))
    output.publish(make_request(tmp_path))
    theme_key = next(key for key in store.objects if key.startswith("assets/theme/"))
    css = store.objects[theme_key].decode()

    background = re.search(r"\.site-header \{\n  background: (#[0-9a-f]{6});", css)
    assert background is not None
    assert contrast_ratio("#ffffff", background.group(1)) >= 4.5
    assert "  color: #ffffff;" in css
    assert ".site-header a { color: #ffffff; }" in css
    assert ".site-header a:hover { color: #e2e8f0; }" in css
    assert ".site-header a:focus-visible { outline-color: #ffffff; }" in css
    assert "padding: 1.25rem 1.5rem 1.1rem;" in css
    assert "max-height: 3.5rem;" in css
    assert "max-width: min(100%, 24rem);" in css
    assert "padding: 0.2rem 0.4rem;" in css


@pytest.mark.parametrize(
    "logo_bytes",
    [
        make_rgba_logo_png(transparent=False, light=True),
        make_rgba_logo_png(transparent=True, light=False),
    ],
)
def test_dark_or_opaque_logo_keeps_light_surface_header(tmp_path: Path, logo_bytes: bytes) -> None:
    assert not is_light_transparent_png(logo_bytes)
    logo_path = tmp_path / "logo.png"
    logo_path.write_bytes(logo_bytes)
    store = FakeS3()
    output = make_output(store, logo_path=str(logo_path))
    output.publish(make_request(tmp_path))
    theme_key = next(key for key in store.objects if key.startswith("assets/theme/"))
    css = store.objects[theme_key].decode()

    assert re.search(r"\.site-header \{\n  background: var\(--surface\);", css)
    assert ".site-header a { color: #ffffff; }" not in css
    assert "padding: 1.25rem 1.5rem 1.1rem;" in css


def test_search_index_contents(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))
    manifest = json.loads(store.objects["search/index.json"])
    assert manifest["documents"] == 1
    assert manifest["vocabulary"]  # terms are indexed
    # Transcript tokens are indexed; metadata terms too.
    assert "gospel" in manifest["vocabulary"]
    assert "jane" in manifest["vocabulary"]  # preacher is metadata
    # Chunk exists at the hashed key the manifest points to.
    shard = manifest["vocabulary"]["gospel"]
    chunk_key = manifest["chunks"][shard]
    assert chunk_key in store.objects
    chunk = json.loads(store.objects[chunk_key])
    assert "gospel" in chunk["postings"]
    assert store.cache_control[chunk_key] == "public, max-age=31536000, immutable"
    # Metadata matches outrank transcript-only matches.
    preacher_posting = (
        chunk["postings"].get("jane")
        or json.loads(store.objects[manifest["chunks"][manifest["vocabulary"]["jane"]]])[
            "postings"
        ]["jane"]
    )
    assert preacher_posting[0][1] & 1  # FIELD_METADATA bit set


def test_feed_and_sitemap(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store, feed_owner_email="podcast@example.org")
    output.publish(make_request(tmp_path))
    feed = store.objects["feed.xml"].decode()
    assert "<rss" in feed
    assert "georg-archive:georg:test:service-1:archive" in feed
    assert "audio/mpeg" in feed
    assert "itunes:duration" in feed
    assert "podcast@example.org" in feed
    assert "https://sermons.example.org/assets/media/" in feed

    sitemap = store.objects["sitemap.xml"].decode()
    assert "https://sermons.example.org/sermons/2026/" in sitemap
    assert "_meta" not in sitemap

    robots = store.objects["robots.txt"].decode()
    assert "_meta" in robots


def test_two_sermons_browse_pages(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, key="georg:test:service-1:archive"))
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:service-2:archive",
            title="Second Sermon",
            preacher="John Smith",
            service_date=date(2026, 11, 8),
        )
    )
    assert "preachers/index.html" in store.objects
    assert "preachers/jane-doe/index.html" in store.objects
    assert "preachers/john-smith/index.html" in store.objects
    assert "occasions/advent/index.html" in store.objects
    assert "series/advent/index.html" not in store.objects
    assert "years/2025-2026/index.html" in store.objects
    assert "scripture/index.html" not in store.objects
    assert not any(k.startswith("scripture/") for k in store.objects)
    catalog = json.loads(store.objects["catalog.json"])
    assert len(catalog["sermons"]) == 2

    # Relative links from a group page reach root-level assets.
    group = store.objects["preachers/jane-doe/index.html"].decode()
    assert "../../assets/theme/" in group

    # Unpublishing one sermon keeps the other fully indexed.
    output.unpublish("georg:test:service-1:archive")
    catalog = json.loads(store.objects["catalog.json"])
    assert len(catalog["sermons"]) == 1
    assert catalog["sermons"][0]["title"] == "Second Sermon"


def read_latest(store: FakeS3, prefix: str = "") -> dict[str, Any]:
    return json.loads(store.objects[f"{prefix}latest.json"])


def test_latest_json_initial_publish(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))
    latest = read_latest(store)
    sermon = latest["sermon"]
    assert latest["archive_url"] == "https://sermons.example.org"
    assert sermon["publication_key"] == "georg:test:service-1:archive"
    assert sermon["title"] == "Great Expectations"
    assert sermon["date"] == "2026-11-01"
    assert sermon["preacher"] == "Jane Doe"
    assert sermon["series"] == "Advent"
    assert sermon["scripture"] == ["John 3:16-17"]
    assert sermon["summary"] == "A sermon about hope."
    assert sermon["audio_url"].startswith("https://sermons.example.org/assets/media/")
    assert sermon["audio_bytes"] == len(AUDIO)
    assert sermon["duration_seconds"] == 1800
    assert "We read from the Gospel today." in sermon["transcript"]
    assert sermon["sermon_url"].startswith("https://sermons.example.org/sermons/2026/")
    assert store.cache_control["latest.json"].startswith("public, max-age=")
    catalog_cc = store.cache_control["catalog.json"]
    assert store.cache_control["latest.json"] == catalog_cc


def test_latest_json_newer_and_backfill(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, key="georg:test:service-1:archive"))

    # A newer sermon replaces latest.json.
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:service-2:archive",
            title="Newer Sermon",
            service_date=date(2026, 11, 8),
        )
    )
    assert read_latest(store)["sermon"]["title"] == "Newer Sermon"

    # An older backfill must NOT overwrite latest.json.
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:service-0:archive",
            title="Ancient Backfill",
            service_date=date(2026, 10, 25),
        )
    )
    latest = read_latest(store)
    assert latest["sermon"]["title"] == "Newer Sermon"
    assert latest["sermon"]["date"] == "2026-11-08"


def test_latest_json_preserves_machine_notice_verbatim(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, transcript="[Machine Transcription] These words remain."))
    latest = read_latest(store)
    assert latest["sermon"]["transcript"] == "[Machine Transcription] These words remain."
    assert "Machine Transcription" not in render.teaser_text(
        {"transcript_markdown": "[Machine Transcription] These words remain."}
    )


def test_latest_json_metadata_update(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))
    output.publish(make_request(tmp_path, title="Corrected Title", transcript="New words."))
    latest = read_latest(store)
    assert latest["sermon"]["title"] == "Corrected Title"
    assert latest["sermon"]["transcript"] == "New words."


def test_latest_json_unpublish_fallback(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, key="georg:test:service-1:archive"))
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:service-2:archive",
            title="Newer Sermon",
            service_date=date(2026, 11, 8),
        )
    )
    output.unpublish("georg:test:service-2:archive")
    latest = read_latest(store)
    assert latest["sermon"]["title"] == "Great Expectations"

    output.unpublish("georg:test:service-1:archive")
    latest = read_latest(store)
    assert latest["sermon"] is None
    assert latest["archive_url"] == "https://sermons.example.org"


def test_latest_json_invalidated(tmp_path: Path) -> None:
    store = FakeS3()
    invalidator = FakeInvalidator()
    output = make_output(store, invalidator, cloudfront_distribution_id="DIST")
    output.publish(make_request(tmp_path))
    all_paths = [p for _, paths in invalidator.batches for p in paths]
    assert "/latest.json" in all_paths


def test_latest_json_deterministic(tmp_path: Path) -> None:
    one, two = FakeS3(), FakeS3()
    make_output(one).publish(make_request(tmp_path))
    make_output(two).publish(make_request(tmp_path))
    assert one.objects["latest.json"] == two.objects["latest.json"]


def test_malformed_transcript_links_do_not_raise(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    request = make_request(
        tmp_path, transcript="See [bad link](http://[broken for details.\n\nMore text."
    )
    output.publish(request)  # must not raise
    page_key = next(k for k in store.objects if k.startswith("sermons/"))
    page = store.objects[page_key].decode()
    assert "bad link" in page


def test_year_correction_keeps_stable_url(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    first = output.publish(make_request(tmp_path))
    corrected = make_request(tmp_path, service_date=date(2025, 11, 2))
    second = output.publish(corrected)
    assert second.url == first.url
    assert "/sermons/2026/" in (second.url or "")


def test_preacher_whitespace_variants_merge_into_one_person(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(
        make_request(tmp_path, key="georg:test:service-1:archive", preacher="John Smith")
    )
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:service-2:archive",
            preacher="John  Smith",
            service_date=date(2026, 11, 8),
        )
    )
    preacher_pages = sorted(
        k for k in store.objects if k.startswith("preachers/") and k.count("/") == 2
    )
    assert preacher_pages == ["preachers/john-smith/index.html"]
    page = store.objects[preacher_pages[0]].decode()
    assert page.count('<li class="sermon-entry">') == 2


def test_interrupted_update_marks_manifest_incomplete_and_republish_restores(
    tmp_path: Path,
) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, transcript="Original words here indeed."))
    sermon_key = next(key for key in store.objects if key.startswith("sermons/"))
    original_page = store.objects[sermon_key]

    store.fail_on_put_key = "index.html"
    with pytest.raises(PutError):
        output.publish(make_request(tmp_path, title="Interrupted update"))
    assert store.objects[sermon_key] != original_page
    manifest = json.loads(store.objects["_meta/build.json"])
    assert manifest["complete"] is False

    output.publish(make_request(tmp_path, transcript="Original words here indeed."))
    assert store.objects[sermon_key] == original_page


def test_interrupted_write_restored_on_republish(tmp_path: Path) -> None:
    # An interrupted edit writes a same-size object but crashes before the manifest;
    # republishing the original must restore the original bytes, not skip the write.
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, transcript="Original words here indeed."))
    index_before = store.objects["index.html"]

    corrupted = FakeS3()
    corrupted.objects = dict(store.objects)
    corrupted.cache_control = dict(store.cache_control)
    corrupted.hashes = dict(store.hashes)
    # Simulate the interrupted foreign write: same length, different bytes.
    corrupt_home = index_before.replace(b"Sermon Archive", b"X" * len("Sermon Archive"), 1)
    assert len(corrupt_home) == len(index_before)
    corrupted.objects["index.html"] = corrupt_home
    corrupted.hashes["index.html"] = hashlib.sha256(corrupt_home).hexdigest()
    manifest = json.loads(corrupted.objects["_meta/build.json"])
    manifest["complete"] = False  # the interrupted build never wrote its completion record
    corrupted.objects["_meta/build.json"] = json.dumps(manifest, sort_keys=True).encode()

    output2 = StaticArchiveOutput(
        OutputConfig(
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
            renditions=("sermon",),
            transcript=True,
        ),
        store=corrupted,
        clock=fixed_clock,
    )
    output2.publish(make_request(tmp_path, transcript="Original words here indeed."))
    assert corrupted.objects["index.html"] == index_before


def test_env_bucket_reference_resolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCHIVE_BUCKET", "real-bucket-name")
    captured: dict[str, str] = {}

    import georg.modules.outputs.static_archive.output as output_mod

    real_store = FakeS3()

    def fake_default_store(**kwargs: object) -> FakeS3:
        captured["bucket"] = str(kwargs["bucket"])
        return real_store

    monkeypatch.setattr(output_mod, "default_store", fake_default_store)
    config = OutputConfig(
        name="archive",
        type="static_archive",
        options={
            "bucket": "env:ARCHIVE_BUCKET",
            "base_url": "https://sermons.example.org",
            "church_name": "Example Church",
            "archive_title": "Sermon Archive",
            "accent": "#354f8c",
        },
        renditions=("sermon",),
        transcript=True,
    )
    output = StaticArchiveOutput(config, clock=fixed_clock)
    assert captured["bucket"] == "real-bucket-name"
    output.publish(make_request(tmp_path))
    assert real_store.objects


def test_search_requires_all_terms() -> None:
    from georg.modules.outputs.static_archive.search import search_js

    js = search_js().decode()
    # AND semantics: per-term intersection logic is present in the client script.
    assert "common" in js
    assert "delete common[doc]" in js


def test_connection_check(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    result = output.check()
    assert result.ok
    assert "sermons-bucket" in result.message
    assert "no build yet" in result.message

    request = make_request(tmp_path, key="georg:test:service-1:archive")
    output.publish(request)
    result = output.check()
    assert result.ok
    assert "1 publication state(s)" in result.message


def test_connection_check_failure_no_secret_leak(tmp_path: Path) -> None:
    class FailingStore(FakeS3):
        def head(self, key: str) -> Any:
            raise ConnectionError("denied for user AKIATESTUSEREXAMPLE")

    store = FailingStore()
    output = make_output(
        store,
        auth_mode="access_key",
        access_key_id="AKIATESTUSEREXAMPLE",
        secret_access_key="secret-key-material",
    )
    result = output.check()
    assert not result.ok
    assert "secret-key-material" not in result.message
    assert "AKIATESTUSEREXAMPLE" not in result.message


def test_provider_presets_validation() -> None:
    base = {
        "bucket": "sermons",
        "base_url": "https://sermons.example.org",
        "church_name": "Example Church",
        "archive_title": "Sermons",
        "accent": "#354f8c",
        "auth_mode": "access_key",
        "access_key_id": "key-id",
        "secret_access_key": "secret",
    }
    r2 = StaticArchiveOptions.model_validate(
        {
            **base,
            "provider": "r2",
            "endpoint_url": "https://account.r2.cloudflarestorage.com",
        }
    )
    assert r2.region == "auto"
    assert r2.cloudfront_distribution_id is None
    retained_region = StaticArchiveOptions.model_validate(
        {
            **base,
            "provider": "r2",
            "region": "eu-west-1",
            "endpoint_url": "https://account.r2.cloudflarestorage.com",
        }
    )
    assert retained_region.region == "auto"

    minio = StaticArchiveOptions.model_validate(
        {
            **base,
            "provider": "minio",
            "endpoint_url": "https://minio.example.org",
        }
    )
    assert minio.addressing_style == "path"

    with pytest.raises(ValueError, match="https endpoint"):
        StaticArchiveOptions.model_validate(
            {
                **base,
                "provider": "r2",
                "endpoint_url": "http://account.r2.cloudflarestorage.com",
            }
        )
    with pytest.raises(ValueError, match="AWS-native"):
        StaticArchiveOptions.model_validate(
            {
                **base,
                "provider": "aws",
                "endpoint_url": "https://s3.us-east-1.amazonaws.com",
            }
        )

    custom = StaticArchiveOptions.model_validate(base)
    assert custom.provider == "custom"
    assert custom.auth_mode == "access_key"


@pytest.mark.parametrize(
    ("provider", "endpoint"),
    (
        ("r2", "https://account.r2.cloudflarestorage.com"),
        ("backblaze", "https://s3.us-east-005.backblazeb2.com"),
        ("minio", "https://minio.example.org"),
    ),
)
def test_non_aws_providers_require_access_key_and_endpoint(provider: str, endpoint: str) -> None:
    base = {
        "bucket": "sermons",
        "base_url": "https://sermons.example.org",
        "church_name": "Example Church",
        "archive_title": "Sermons",
        "accent": "#354f8c",
        "auth_mode": "access_key",
        "access_key_id": "key-id",
        "secret_access_key": "secret",
    }
    with pytest.raises(ValueError, match="access_key"):
        StaticArchiveOptions.model_validate(
            {
                **base,
                "provider": provider,
                "endpoint_url": endpoint,
                "auth_mode": "instance_role",
                "access_key_id": None,
                "secret_access_key": None,
            }
        )
    with pytest.raises(ValueError, match="endpoint_url"):
        StaticArchiveOptions.model_validate({**base, "provider": provider})


def test_feed_cache_ttl_is_five_minutes(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    assert store.cache_control["feed.xml"] == "public, max-age=300"
    assert store.cache_control["index.html"] == "public, max-age=60"
    assert store.cache_control["_meta/build.json"] == "no-store"


def test_default_store_provider_client_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    import boto3

    from georg.modules.outputs.static_archive.storage import default_store

    calls: list[dict[str, Any]] = []

    def fake_client(service: str, **kwargs: Any) -> object:
        assert service == "s3"
        calls.append(kwargs)
        return object()

    monkeypatch.setattr(boto3, "client", fake_client)

    def build(**overrides: Any) -> dict[str, Any]:
        kwargs = {
            "bucket": "sermons",
            "provider": "custom",
            "region": None,
            "endpoint_url": None,
            "addressing_style": None,
            "auth_mode": "access_key",
            "access_key_id": "key",
            "secret_access_key": "secret",
        }
        kwargs.update(overrides)
        default_store(**kwargs)
        return calls.pop()

    r2 = build(provider="r2", endpoint_url="https://account.r2.cloudflarestorage.com")
    assert r2["region_name"] == "auto"
    retained_r2_region = build(
        provider="r2",
        region="eu-west-1",
        endpoint_url="https://account.r2.cloudflarestorage.com",
    )
    assert retained_r2_region["region_name"] == "auto"
    assert r2["endpoint_url"] == "https://account.r2.cloudflarestorage.com"
    assert r2["config"].request_checksum_calculation == "when_required"
    assert r2["config"].response_checksum_validation == "when_required"

    minio = build(
        provider="minio", endpoint_url="https://minio.example.org", addressing_style="path"
    )
    assert minio["config"].request_checksum_calculation == "when_required"
    assert minio["config"].s3 == {"addressing_style": "path"}

    backblaze = build(
        provider="backblaze",
        region="us-east-005",
        endpoint_url="https://s3.us-east-005.backblazeb2.com",
    )
    assert backblaze["region_name"] == "us-east-005"
    assert backblaze["config"].response_checksum_validation == "when_required"

    aws = build(provider="aws", region="us-east-1")
    assert aws["region_name"] == "us-east-1"
    assert aws["endpoint_url"] is None
    assert aws["config"] is None

    custom_endpoint = build(endpoint_url="https://s3-compatible.example.org")
    assert custom_endpoint["config"].request_checksum_calculation == "when_required"


def test_connection_check_write_probe_stays_inside_prefix() -> None:
    store = FakeS3()
    output = make_output(store, prefix="georg/")
    result = output.check()
    assert result.ok
    probes = [key for key in store.puts if key.startswith("georg/_meta/connection-probe-")]
    assert len(probes) == 1
    assert probes[0].endswith(".txt")
    assert probes[0] in store.deletes
    assert probes[0] not in store.objects
    public_probes = [key for key in store.puts if key.startswith("georg/connection-probe-")]
    assert len(public_probes) == 1
    assert public_probes[0].endswith("/index.html")
    assert public_probes[0] in store.deletes
    assert all(key.startswith("georg/") for key in [*store.puts, *store.deletes])
    assert "write probe passed" in result.message


def test_connection_check_skips_unwritten_public_probe_cleanup() -> None:
    store = FakeS3(fail_on_put=2)
    result = make_output(store).check()
    assert result.ok
    assert "public serving probe setup failed" in result.message
    assert len(store.deletes) == 1
    assert store.deletes[0].startswith("_meta/connection-probe-")


def test_connection_check_public_serving_range() -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    def good_get(
        url: str, headers: dict[str, str], timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        calls.append((url, headers))
        if "/_meta/" in url:
            return 403, {"Content-Type": "text/html; charset=utf-8"}, b""
        if "Range" in headers:
            return 206, {"Content-Type": "text/html; charset=utf-8"}, b"g"
        return (
            200,
            {"Content-Type": "text/html; charset=utf-8"},
            b"<!doctype html><title>connection probe</title>\n",
        )

    store = FakeS3()
    result = make_output(store, http_get=good_get).check()
    assert result.ok
    assert "GET 200" in result.message
    assert "Range 206" in result.message
    assert calls[0][0].startswith("https://sermons.example.org/connection-probe-")
    assert calls[0][0].endswith("/")
    assert not calls[0][0].endswith("index.html")
    assert calls[1][1] == {"Range": "bytes=0-0"}
    assert "_meta" not in result.message

    def exposed_meta_get(
        url: str, headers: dict[str, str], timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        if "/_meta/" in url:
            return (
                200,
                {"Content-Type": "text/plain; charset=utf-8"},
                b"georg static archive connection probe\n",
            )
        if "Range" in headers:
            return 206, {"Content-Type": "text/html; charset=utf-8"}, b"g"
        return (
            200,
            {"Content-Type": "text/html; charset=utf-8"},
            b"<!doctype html><title>connection probe</title>\n",
        )

    result = make_output(FakeS3(), http_get=exposed_meta_get).check()
    assert result.ok
    assert "internal _meta probe is publicly readable" in result.message

    def buffered_get(
        url: str, headers: dict[str, str], timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        if "/_meta/" in url:
            return 403, {"Content-Type": "text/html; charset=utf-8"}, b""
        return (
            200,
            {"Content-Type": "text/html; charset=utf-8"},
            b"<!doctype html><title>connection probe</title>\n",
        )

    result = make_output(FakeS3(), http_get=buffered_get).check()
    assert result.ok
    assert "not 206 Partial Content" in result.message

    def offline_get(
        url: str, headers: dict[str, str], timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        raise OSError("offline")

    result = make_output(FakeS3(), http_get=offline_get).check()
    assert result.ok
    assert "not reachable" in result.message

    def unrewritten_get(
        url: str, headers: dict[str, str], timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        if "/_meta/" in url:
            return 403, {"Content-Type": "text/html; charset=utf-8"}, b""
        return 404, {"Content-Type": "text/html; charset=utf-8"}, b""

    result = make_output(FakeS3(), http_get=unrewritten_get).check()
    assert result.ok
    assert "directory-style URL" in result.message
    assert "index.html rewrites" in result.message

    def fallback_get(
        url: str, headers: dict[str, str], timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        if "/_meta/" in url:
            return 200, {"Content-Type": "text/html; charset=utf-8"}, b"<title>fallback</title>"
        if "Range" in headers:
            return 206, {"Content-Type": "text/html; charset=utf-8"}, b"g"
        return 200, {"Content-Type": "text/html; charset=utf-8"}, b"<title>fallback</title>"

    result = make_output(FakeS3(), http_get=fallback_get).check()
    assert result.ok
    assert "did not return the uploaded probe object" in result.message
    assert "internal _meta probe is publicly readable" not in result.message


def test_connection_check_collision_only_before_first_build(tmp_path: Path) -> None:
    store = FakeS3(objects={"index.html": b"legacy", "feed.xml": b"legacy feed"})
    result = make_output(store).check()
    assert result.ok
    assert "collision warning" in result.message
    assert "first publish or rebuild will refuse" in result.message
    assert "non-empty prefix" in result.message
    assert "index.html" in result.message and "feed.xml" in result.message

    built = FakeS3()
    make_output(built).publish(make_request(tmp_path))
    built.objects["index.html"] = b"foreign replacement"
    result = make_output(built).check()
    assert result.ok
    assert "collision warning" not in result.message


@pytest.mark.parametrize(
    ("prefix", "foreign_key"),
    (
        ("", "index.html"),
        ("", "feed.xml"),
        ("georg/", "georg/index.html"),
        ("georg/", "georg/feed.xml"),
    ),
)
def test_first_publish_refuses_foreign_boundary_objects_without_writes(
    tmp_path: Path, prefix: str, foreign_key: str
) -> None:
    store = FakeS3(objects={foreign_key: b"legacy bytes"})
    output = make_output(store, prefix=prefix)

    with pytest.raises(ModuleError, match="will not overwrite or delete files it did not create"):
        output.publish(make_request(tmp_path))
    assert store.puts == []
    assert store.deletes == []
    assert store.objects[foreign_key] == b"legacy bytes"

    remedy = "different empty prefix" if prefix else "non-empty prefix such as 'georg/'"
    with pytest.raises(ModuleError, match=remedy):
        output.rebuild()
    assert store.puts == []
    assert store.deletes == []
    assert store.objects[foreign_key] == b"legacy bytes"


def test_empty_s3_folder_marker_does_not_block_first_publish(tmp_path: Path) -> None:
    store = FakeS3(objects={"georg/": b""})
    output = make_output(store, prefix="georg/")

    output.publish(make_request(tmp_path))
    assert store.objects["georg/"] == b""
    assert "georg/_meta/build.json" in store.objects
    assert "georg/index.html" in store.objects


def test_short_truncated_listing_does_not_hide_content_behind_folder_marker(
    tmp_path: Path,
) -> None:
    class ShortPageStore(FakeS3):
        def list_keys(self, prefix: str, max_keys: int | None = None) -> list[str]:
            if max_keys is not None and prefix == "georg/":
                return ["georg/"]
            return super().list_keys(prefix, max_keys)

    store = ShortPageStore(
        objects={"georg/": b"", "georg/search/index.html": b"legacy search page"}
    )
    output = make_output(store, prefix="georg/")

    with pytest.raises(ModuleError, match="will not overwrite or delete files it did not create"):
        output.publish(make_request(tmp_path))
    assert store.puts == []
    assert store.objects["georg/search/index.html"] == b"legacy search page"


def test_first_publish_refuses_nested_foreign_object_inside_managed_prefix(
    tmp_path: Path,
) -> None:
    store = FakeS3(objects={"georg/search/index.html": b"legacy search page"})
    output = make_output(store, prefix="georg/")

    with pytest.raises(ModuleError, match="will not overwrite or delete files it did not create"):
        output.publish(make_request(tmp_path))
    assert store.puts == []
    assert store.deletes == []
    assert store.objects["georg/search/index.html"] == b"legacy search page"


def test_markerless_empty_build_manifest_does_not_prove_ownership(tmp_path: Path) -> None:
    forged_manifest = json.dumps({"schema": 1, "built_at": NOW.isoformat(), "objects": {}}).encode()
    store = FakeS3(objects={"_meta/build.json": forged_manifest, "index.html": b"legacy"})
    output = make_output(store)

    with pytest.raises(ModuleError, match="will not overwrite or delete files it did not create"):
        output.publish(make_request(tmp_path))
    assert store.puts == []
    assert store.objects["index.html"] == b"legacy"


def test_empty_prefix_refuses_preexisting_foreign_bucket_objects(tmp_path: Path) -> None:
    store = FakeS3(objects={"audio/legacy-sermon.mp3": b"legacy audio"})
    output = make_output(store)
    with pytest.raises(ModuleError, match="Georg did not create"):
        output.publish(make_request(tmp_path))
    assert store.puts == []
    assert store.deletes == []
    assert store.objects["audio/legacy-sermon.mp3"] == b"legacy audio"


def test_successful_first_publish_writes_owned_build_lineage_and_retries(
    tmp_path: Path,
) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))

    manifest = json.loads(store.objects["_meta/build.json"])
    assert manifest["schema"] == 1
    assert manifest["generator"] == "georg.static_archive"
    assert manifest["objects"]["index.html"]
    assert manifest["objects"]["feed.xml"]

    output.publish(make_request(tmp_path, title="Retried Title"))
    output.rebuild()
    output.unpublish("georg:test:service-1:archive")
    assert json.loads(store.objects["_meta/build.json"])["generator"] == "georg.static_archive"


def test_write_boundary_property_across_publish_rebuild_withdrawal_and_check(
    tmp_path: Path,
) -> None:
    foreign = {
        "legacy/audio/2015-sermon.mp3": b"legacy audio bytes",
        "legacy-site/index.html": b"legacy html bytes",
    }
    store = FakeS3(objects=dict(foreign))
    logo = tmp_path / "logo.png"
    logo.write_bytes(b"\x89PNG\r\n\x1a\nfake logo")
    output = make_output(store, prefix="georg/", logo_path=str(logo))
    output.publish(make_request(tmp_path, key="georg:test:service-1:archive"))
    output.publish(make_request(tmp_path, key="georg:test:service-1:archive", title="Edited"))
    output.rebuild()
    output.unpublish("georg:test:service-1:archive")
    result = output.check()
    assert result.ok

    mutating_keys = [*store.puts, *store.deletes]
    assert mutating_keys
    assert any(key.startswith("georg/assets/branding/logo-") for key in store.puts)
    assert any(key.startswith("georg/assets/media/") for key in store.deletes)
    assert any(key.startswith("georg/preachers/jane-doe/") for key in store.deletes)
    assert all(key.startswith("georg/") for key in mutating_keys)
    for key, data in foreign.items():
        assert store.objects[key] == data  # byte-for-byte untouched


def test_empty_prefix_operations_never_touch_foreign_objects_added_after_ownership(
    tmp_path: Path,
) -> None:
    from georg.modules.outputs.static_archive.storage import is_managed_archive_key

    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))
    foreign = {
        "legacy/audio/2015-sermon.mp3": b"legacy audio bytes",
        "legacy-site/index.html": b"legacy html bytes",
    }
    store.objects.update(foreign)
    store.puts.clear()
    store.deletes.clear()

    output.publish(make_request(tmp_path, title="Edited"))
    output.rebuild()
    output.unpublish("georg:test:service-1:archive")
    assert output.check().ok

    mutating_keys = [*store.puts, *store.deletes]
    assert mutating_keys
    assert all(is_managed_archive_key(key) for key in mutating_keys)
    for key, data in foreign.items():
        assert store.objects[key] == data


def test_scoped_object_store_rejects_mutations_outside_boundary() -> None:
    from georg.modules.outputs.static_archive.storage import (
        ScopedObjectStore,
        WriteBoundaryError,
    )

    backing = FakeS3()
    scoped = ScopedObjectStore(backing, "georg/")
    for key in (
        "other/index.html",
        "/georg/index.html",
        "georg/../escape.txt",
        "georg//double-slash.txt",
        "georg/unmanaged.txt",
    ):
        with pytest.raises(WriteBoundaryError):
            scoped.put(key, b"x", content_type="text/plain", cache_control="no-store")
        with pytest.raises(WriteBoundaryError):
            scoped.delete(key)
    assert backing.puts == []
    assert backing.deletes == []

    scoped.put("georg/index.html", b"x", content_type="text/html", cache_control="no-store")
    scoped.delete("georg/index.html")
    assert backing.puts == ["georg/index.html"]
    assert backing.deletes == ["georg/index.html"]

    root_scoped = ScopedObjectStore(backing, "")
    for key in ("../escape.txt", "/absolute.txt", "legacy/audio.mp3"):
        with pytest.raises(WriteBoundaryError):
            root_scoped.put(key, b"x", content_type="text/plain", cache_control="no-store")
    assert backing.puts == ["georg/index.html"]


def test_connection_check_r2_has_no_cloudfront_requirement() -> None:
    store = FakeS3()
    result = make_output(
        store,
        provider="r2",
        region=None,
        endpoint_url="https://account.r2.cloudflarestorage.com",
        auth_mode="access_key",
        access_key_id="key-id",
        secret_access_key="secret-key",
    ).check()
    assert result.ok
    assert "CloudFront" not in result.message


def test_boto3_store_bounded_prefix_list() -> None:
    from georg.modules.outputs.static_archive.storage import Boto3ObjectStore

    calls: list[dict[str, Any]] = []

    class FakeClient:
        def list_objects_v2(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            return {"Contents": [{"Key": "georg/index.html"}], "IsTruncated": True}

    store = Boto3ObjectStore(FakeClient(), "sermons")  # type: ignore[arg-type]
    assert store.list_keys("georg/", max_keys=1) == ["georg/index.html"]
    assert calls == [{"Bucket": "sermons", "Prefix": "georg/", "MaxKeys": 1}]


def test_boto3_put_file_streams_with_object_headers(tmp_path: Path) -> None:
    from georg.modules.outputs.static_archive.storage import Boto3ObjectStore

    path = tmp_path / "video.mp4"
    payload = b"streaming video payload" * 1000
    path.write_bytes(payload)
    uploads: list[tuple[str, str, str, dict[str, Any]]] = []

    class FakeClient:
        def upload_file(
            self, filename: str, bucket: str, key: str, *, ExtraArgs: dict[str, Any]
        ) -> None:
            uploads.append((filename, bucket, key, ExtraArgs))

        def put_object(self, **kwargs: Any) -> None:
            raise AssertionError("large files must not use buffered put_object")

    store = Boto3ObjectStore(FakeClient(), "sermons")  # type: ignore[arg-type]
    store.put_file(
        "georg/assets/video/object.mp4",
        path,
        content_type="video/mp4",
        cache_control="public, max-age=31536000, immutable",
        content_disposition='inline; filename="sermon.mp4"',
    )
    assert len(uploads) == 1
    filename, bucket, key, extra = uploads[0]
    assert filename == str(path)
    assert bucket == "sermons"
    assert key == "georg/assets/video/object.mp4"
    assert extra["ContentType"] == "video/mp4"
    assert extra["CacheControl"] == "public, max-age=31536000, immutable"
    assert extra["ContentDisposition"] == 'inline; filename="sermon.mp4"'
    assert extra["Metadata"] == {"sha256": hashlib.sha256(payload).hexdigest()}


def test_scoped_put_file_enforces_write_boundary(tmp_path: Path) -> None:
    from georg.modules.outputs.static_archive.storage import ScopedObjectStore, WriteBoundaryError

    path = tmp_path / "video.mp4"
    path.write_bytes(b"video")
    backing = FakeS3()
    scoped = ScopedObjectStore(backing, "georg/")
    with pytest.raises(WriteBoundaryError):
        scoped.put_file(
            "other/assets/video/x.mp4",
            path,
            content_type="video/mp4",
            cache_control="immutable",
        )
    scoped.put_file(
        "georg/assets/video/x.mp4",
        path,
        content_type="video/mp4",
        cache_control="immutable",
    )
    assert backing.objects["georg/assets/video/x.mp4"] == b"video"
    assert backing.content_types["georg/assets/video/x.mp4"] == "video/mp4"
    assert backing.cache_control["georg/assets/video/x.mp4"] == "immutable"


# ----- ADR 0007 PR 3: external audio publication states ---------------------


def import_item(**kwargs: Any) -> ExternalSermonImport:
    defaults: dict[str, Any] = {
        "legacy_id": "2015-03-01-sermon",
        "service_date": date(2015, 3, 1),
        "title": "Legacy Sermon",
        "url": "https://podcast-files.example.org/audio/2015-03-01-sermon.mp3",
        "size": 24_117_248,
        "mime": "audio/mpeg",
        "duration_ms": 1_830_000,
        "key": "audio/2015-03-01-sermon.mp3",
    }
    defaults.update(kwargs)
    return ExternalSermonImport(**defaults)


def state_objects(store: FakeS3) -> list[dict[str, Any]]:
    return [
        json.loads(store.objects[k])
        for k in sorted(store.objects)
        if "_meta/publications/" in k and k.endswith(".json")
    ]


def test_import_external_sermon(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    refs = output.import_external_sermons([import_item()])
    assert len(refs) == 1
    assert refs[0].url and refs[0].url.startswith(
        "https://sermons.example.org/sermons/2015/2015-03-01-legacy-sermon"
    )

    states = state_objects(store)
    assert len(states) == 1
    state = states[0]
    assert state["schema"] == 2
    assert state["state"] == "published"
    assert state["publication_key"].startswith("georg:example-church:legacy-import:")
    assert state["publication_key"].endswith(":archive")
    audio = state["audio"]
    assert audio["external"] is True
    assert audio["url"] == "https://podcast-files.example.org/audio/2015-03-01-sermon.mp3"
    assert audio["size"] == 24_117_248
    assert audio["mime"] == "audio/mpeg"
    assert audio["duration_ms"] == 1_830_000
    assert audio["key"] == "audio/2015-03-01-sermon.mp3"
    assert "sha256" not in audio

    # No audio bytes are ever uploaded for external sermons.
    assert not any(k.startswith("assets/media/") for k in store.puts)

    page = store.objects[state["canonical_path"] + "index.html"].decode()
    assert '<audio class="audio-player" controls preload="metadata" ' in page
    assert 'src="https://podcast-files.example.org/audio/2015-03-01-sermon.mp3"' in page
    assert "sermons.example.org/https" not in page  # base never prepended

    feed = store.objects["feed.xml"].decode()
    assert (
        '<enclosure url="https://podcast-files.example.org/audio/2015-03-01-sermon.mp3" '
        'length="24117248" type="audio/mpeg"/>' in feed
    )
    assert "<itunes:duration>1830</itunes:duration>" in feed

    catalog = json.loads(store.objects["catalog.json"])
    assert catalog["sermons"][0]["audio_url"] == (
        "https://podcast-files.example.org/audio/2015-03-01-sermon.mp3"
    )
    latest = json.loads(store.objects["latest.json"])
    assert latest["sermon"]["audio_url"] == (
        "https://podcast-files.example.org/audio/2015-03-01-sermon.mp3"
    )
    assert latest["sermon"]["audio_bytes"] == 24_117_248


def test_import_matches_existing_audio_url_when_blank_title_changes_fallback_id(
    tmp_path: Path,
) -> None:
    from georg.modules.outputs.static_archive.importing import deterministic_legacy_id

    store = FakeS3()
    output = make_output(store)
    service_date = date(2015, 3, 1)
    url = "https://podcast-files.example.org/audio/2015-03-01-sermon.mp3"
    titled_id = deterministic_legacy_id(service_date, "Legacy Sermon", url)
    untitled_id = deterministic_legacy_id(service_date, None, url)
    assert titled_id != untitled_id
    output.import_external_sermons([import_item(legacy_id=titled_id)])
    output.import_external_sermons([import_item(legacy_id=untitled_id, title=None)])
    states = state_objects(store)
    assert len(states) == 1
    assert states[0]["legacy_id"] == titled_id
    assert states[0]["metadata"]["title"] is None


def test_preview_and_import_coalesce_generated_url_variants_in_one_batch(
    tmp_path: Path,
) -> None:
    from georg.modules.outputs.static_archive.importing import deterministic_legacy_id

    store = FakeS3()
    output = make_output(store)
    service_date = date(2015, 3, 1)
    url = "https://podcast-files.example.org/audio/2015-03-01-sermon.mp3"
    titled_id = deterministic_legacy_id(service_date, "Legacy Sermon", url)
    untitled_id = deterministic_legacy_id(service_date, None, url)
    first = import_item(legacy_id=titled_id)
    second = import_item(legacy_id=untitled_id, title=None)
    targets = output.preview_external_import_targets([first, second])
    assert len(set(targets.values())) == 1

    existing_store = FakeS3()
    existing_output = make_output(existing_store)
    existing_output.import_external_sermons([first])
    existing_targets = existing_output.preview_external_import_targets([first, second])
    assert len(set(existing_targets.values())) == 1

    output.import_external_sermons([first, second])
    states = state_objects(store)
    assert len(states) == 1
    assert states[0]["metadata"]["title"] is None


def test_generated_blank_title_update_ignores_explicit_id_sharing_audio_url(
    tmp_path: Path,
) -> None:
    from georg.modules.outputs.static_archive.importing import deterministic_legacy_id

    store = FakeS3()
    output = make_output(store)
    service_date = date(2015, 3, 1)
    url = "https://podcast-files.example.org/audio/2015-03-01-sermon.mp3"
    titled_id = deterministic_legacy_id(service_date, "Legacy Sermon", url)
    untitled_id = deterministic_legacy_id(service_date, None, url)
    output.import_external_sermons([import_item(legacy_id="explicit-copy")])
    output.import_external_sermons([import_item(legacy_id=titled_id)])
    output.import_external_sermons([import_item(legacy_id=untitled_id, title=None)])
    states = state_objects(store)
    assert len(states) == 2
    by_legacy = {state["legacy_id"]: state for state in states}
    assert by_legacy[titled_id]["metadata"]["title"] is None
    assert by_legacy["explicit-copy"]["metadata"]["title"] == "Legacy Sermon"


def test_import_keeps_distinct_explicit_ids_sharing_audio_url(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    first = import_item(legacy_id="explicit-first", title="First Explicit")
    second = import_item(
        legacy_id="explicit-second",
        title="Second Explicit",
        service_date=date(2015, 3, 8),
    )
    targets = output.preview_external_import_targets([first, second])
    assert len(set(targets.values())) == 2
    output.import_external_sermons([first, second])
    states = state_objects(store)
    assert len(states) == 2
    assert {state["legacy_id"] for state in states} == {"explicit-first", "explicit-second"}


def test_external_duration_omitted_when_unknown(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.import_external_sermons([import_item(duration_ms=None)])
    feed = store.objects["feed.xml"].decode()
    assert "<itunes:duration>" not in feed
    assert '<enclosure url="https://podcast-files.example.org/audio/2015-03-01-sermon.mp3"' in feed
    latest = json.loads(store.objects["latest.json"])
    assert latest["sermon"]["duration_seconds"] is None


def test_external_url_validation(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    for bad_url in (
        "http://insecure.example.org/audio.mp3",
        "/relative/path.mp3",
        "not-a-url",
        "https://sermons.example.org/assets/media/deadbeef.mp3",
        "https://sermons.example.org/sermons/2020/x/",
    ):
        with pytest.raises(ModuleError):
            output.import_external_sermons([import_item(url=bad_url)])
    assert not state_objects(store)
    with pytest.raises(ModuleError):
        output.import_external_sermons([import_item(size=0)])
    with pytest.raises(ModuleError):
        output.import_external_sermons([import_item(mime="")])


def test_mixed_archive_schema_v1_and_v2_deterministic(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))  # schema-1 native, dated 2026-11-01
    output.import_external_sermons([import_item()])  # schema-2 external, dated 2015-03-01

    states = sorted(state_objects(store), key=lambda s: s["service_date"])
    assert [s["schema"] for s in states] == [2, 1]

    # Rebuild from scanned state alone reproduces the identical object set.
    snapshot = dict(store.objects)
    output.rebuild()
    assert dict(store.objects) == snapshot

    # Chronological order: newest first in index and feed.
    index = store.objects["index.html"].decode()
    assert index.index("Great Expectations") < index.index("Legacy Sermon")
    feed = store.objects["feed.xml"].decode()
    assert feed.index("Great Expectations") < feed.index("Legacy Sermon")
    # Native item still uses managed audio; external uses its own URL.
    assert "assets/media/" in feed
    assert "https://podcast-files.example.org/audio/2015-03-01-sermon.mp3" in feed

    catalog = json.loads(store.objects["catalog.json"])
    urls = {s["title"]: s["audio_url"] for s in catalog["sermons"]}
    assert urls["Legacy Sermon"].startswith("https://podcast-files.example.org/")
    assert urls["Great Expectations"].startswith("https://sermons.example.org/assets/media/")

    # Newest sermon is the native one in latest.json.
    latest = json.loads(store.objects["latest.json"])
    assert latest["sermon"]["title"] == "Great Expectations"

    # Browse surfaces include both: years index lists 2015 and 2026.
    years = store.objects["years/index.html"].decode()
    assert "2015" in years and "2026" in years
    search_manifest = json.loads(store.objects["search/index.json"])
    assert search_manifest["documents"] == 2


def test_external_withdrawal_never_deletes_audio(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.import_external_sermons([import_item()])
    publication_key = output.import_publication_key("2015-03-01-sermon")

    # Simulate the legacy object living in the same bucket outside the prefix.
    store.objects["audio/2015-03-01-sermon.mp3"] = b"legacy bytes stay forever"
    output.unpublish(publication_key)

    assert store.objects["audio/2015-03-01-sermon.mp3"] == b"legacy bytes stay forever"
    assert "audio/2015-03-01-sermon.mp3" not in store.deletes
    assert not any("audio/2015" in k for k in store.deletes)

    states = state_objects(store)
    assert len(states) == 1
    assert states[0]["state"] == "withdrawn"
    assert states[0]["schema"] == 2
    feed = store.objects["feed.xml"].decode()
    assert "Legacy Sermon" not in feed
    assert "podcast-files.example.org" not in feed
    page = store.objects[states[0]["canonical_path"] + "index.html"].decode()
    assert "no longer available" in page
    assert "<audio" not in page

    # Idempotent retry.
    output.unpublish(publication_key)


def test_import_idempotent_reimport_updates_metadata(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.import_external_sermons([import_item()])
    publication_key = output.import_publication_key("2015-03-01-sermon")
    first_state = state_objects(store)[0]

    output.import_external_sermons([import_item(title="Corrected Title", preacher="Rev. Smith")])
    states = state_objects(store)
    published = [s for s in states if s["publication_key"] == publication_key]
    assert len(published) == 1  # no duplicates
    state = published[0]
    assert state["metadata"]["title"] == "Corrected Title"
    assert state["metadata"]["preacher"] == "Rev. Smith"
    assert state["slug"] == first_state["slug"]  # stable slug survives re-import
    assert state["canonical_path"] == first_state["canonical_path"]
    assert state["first_published_at"] == first_state["first_published_at"]
    assert not any(k.startswith("assets/media/") for k in store.puts)

    # One sermon in the catalog, not two.
    catalog = json.loads(store.objects["catalog.json"])
    assert len(catalog["sermons"]) == 1
    assert catalog["sermons"][0]["title"] == "Corrected Title"


def test_import_batch_single_rebuild(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    items = [
        import_item(
            legacy_id=f"sermon-{n}",
            service_date=date(2015, 3, n + 1),
            title=f"Sermon {n}",
            url=f"https://podcast-files.example.org/audio/sermon-{n}.mp3",
        )
        for n in range(3)
    ]
    refs = output.import_external_sermons(items)
    assert len(refs) == 3
    assert len({r.url for r in refs}) == 3  # distinct slugs
    states = state_objects(store)
    assert len(states) == 3
    feed = store.objects["feed.xml"].decode()
    for n in range(3):
        assert f"https://podcast-files.example.org/audio/sermon-{n}.mp3" in feed


def test_feed_migration_mode(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store, feed_migration_mode=True)
    output.publish(make_request(tmp_path))
    feed = store.objects["feed.xml"].decode()
    assert "<itunes:new-feed-url>https://sermons.example.org/feed.xml</itunes:new-feed-url>" in feed
    assert feed.index("<itunes:new-feed-url>") < feed.index("<item>")

    plain = FakeS3()
    output2 = make_output(plain)
    output2.publish(make_request(tmp_path))
    assert "<itunes:new-feed-url>" not in plain.objects["feed.xml"].decode()


def test_legacy_base_url_validation() -> None:
    store = FakeS3()
    make_output(store, legacy_base_url="https://podcast-files.example.org")
    with pytest.raises(ConfigError):
        make_output(FakeS3(), legacy_base_url="http://insecure.example.org")
    with pytest.raises(ConfigError):
        make_output(FakeS3(), legacy_base_url="not-a-url")


def test_feed_xml_guid_permalink_modes_and_author() -> None:
    output = make_output(FakeS3())
    base_state = {
        "publication_key": "key-1",
        "canonical_path": "sermons/2008/x/",
        "service_date": "2008-01-01",
        "first_published_at": "2008-01-01T12:00:00+00:00",
        "metadata": {"title": "Episode", "preacher": "Rev. A"},
        "audio": {
            "external": True,
            "url": "https://files.example.org/a.mp3",
            "size": 1,
            "mime": "audio/mpeg",
        },
    }
    feed = render.feed_xml(output.options, [base_state]).decode()
    assert '<guid isPermaLink="false">georg-archive:key-1</guid>' in feed
    assert "<itunes:author>Rev. A</itunes:author>" in feed
    custom = dict(base_state, feed_guid="legacy-not-a-url")
    feed = render.feed_xml(output.options, [custom]).decode()
    assert '<guid isPermaLink="false">legacy-not-a-url</guid>' in feed
    permalink = dict(base_state, feed_guid="http://legacy.example.org/episodes/1")
    feed = render.feed_xml(output.options, [permalink]).decode()
    assert '<guid isPermaLink="true">http://legacy.example.org/episodes/1</guid>' in feed


def test_sermon_page_handles_audio_none() -> None:
    output = make_output(FakeS3())
    branding, _assets = output._branding()
    page = render.sermon_page(
        output.options,
        branding,
        {
            "service_date": "2008-01-01",
            "canonical_path": "sermons/2008/x/",
            "metadata": {"title": "Text only"},
            "audio": None,
            "transcript_markdown": "A transcript.",
        },
    ).decode()
    assert "Text only" in page
    assert "A transcript." in page
    assert "<audio" not in page


def test_occasion_axis_prefers_occasion_and_uses_legacy_series(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, key="georg:test:service-1:archive"))
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:service-2:archive",
            title="Explicit Occasion Sermon",
            occasion="Reformation Day",
            service_date=date(2026, 10, 25),
        )
    )
    assert "occasions/advent/index.html" in store.objects
    assert "occasions/reformation-day/index.html" in store.objects
    assert not any(key.startswith("series/") for key in store.objects)
    home = store.objects["index.html"].decode()
    assert ">Occasions</a>" in home
    assert ">Series</a>" not in home


def test_preacher_person_keys_ignore_titles_and_role_suffixes() -> None:
    assert render.canonical_person_key("Seminarian John Example") == render.canonical_person_key(
        "Vicar John Example"
    )
    assert render.canonical_person_key("Vicar Alex Example") == render.canonical_person_key(
        "Pastor Alex Example"
    )
    assert render.canonical_person_key("Rev. Jordan Example") == render.canonical_person_key(
        "Pastor Jordan Example"
    )
    assert render.canonical_person_key(
        "Rev. John Smith, Associate Pastor"
    ) == render.canonical_person_key("John Smith")


def test_preacher_title_merging_and_index_sorting(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:example-seminarian:archive",
            title="First Example Sermon",
            preacher="Seminarian John Example",
            service_date=date(2024, 12, 1),
        )
    )
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:example-vicar:archive",
            title="Second Example Sermon",
            preacher="Vicar John Example",
            service_date=date(2025, 12, 7),
        )
    )
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:jane:archive",
            title="Jane Sermon",
            preacher="Jane Doe",
            service_date=date(2026, 1, 4),
        )
    )
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:john:archive",
            title="John Sermon",
            preacher="John Smith",
            service_date=date(2025, 6, 1),
        )
    )
    assert "preachers/john-example/index.html" in store.objects
    index = store.objects["preachers/index.html"].decode()
    assert "Vicar/Seminarian John Example" in index
    assert index.index("Vicar/Seminarian John Example") < index.index("Jane Doe")
    assert index.index("Jane Doe") < index.index("John Smith")
    group = store.objects["preachers/john-example/index.html"].decode()
    assert group.count('<li class="sermon-entry">') == 2


def test_header_centers_optional_logo_back_link_and_nav(tmp_path: Path) -> None:
    logo = tmp_path / "logo.png"
    logo.write_bytes(b"\x89PNG\r\n\x1a\nfake logo")
    store = FakeS3()
    output = make_output(
        store,
        logo_path=str(logo),
        church_url="https://church.example.org",
    )
    output.publish(make_request(tmp_path))
    home = store.objects["index.html"].decode()
    assert '<div class="header-branding">' in home
    assert "<strong>Sermon Archive</strong>" not in home
    assert '<span class="meta">Example Church</span>' not in home
    assert "← Back to Example Church" in home
    assert home.index('class="logo"') < home.index("← Back to Example Church")
    assert home.index("← Back to Example Church") < home.index('class="site-nav"')
    theme_key = next(
        key for key in store.objects if key.startswith("assets/theme/") and key.endswith(".css")
    )
    theme = store.objects[theme_key].decode()
    assert "justify-content: center;" in theme
    assert "flex-direction: column;" in theme

    plain_store = FakeS3()
    make_output(plain_store).publish(make_request(tmp_path))
    plain_home = plain_store.objects["index.html"].decode()
    assert '<div class="header-branding">' not in plain_home


def test_dense_home_listing_links_metadata_and_defers_audio(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(
        make_request(
            tmp_path,
            occasion="First Sunday in Advent",
            topics=("Hope",),
            transcript="[Machine Transcription] These are the opening words of a transcript.",
        )
    )
    home = store.objects["index.html"].decode()
    assert "<audio" not in home
    assert 'data-audio-src="https://sermons.example.org/assets/media/' in home
    assert "preload=" not in home
    assert 'href="years/2025-2026/"' in home
    assert 'href="preachers/jane-doe/"' in home
    assert 'href="occasions/first-sunday-in-advent/"' in home
    assert 'href="search/#q=John%203%3A16-17"' in home
    assert 'class="topic-chip" href="topics/hope/"' in home
    assert "index.html" not in home
    assert 'class="teaser"' in home
    assert "Topics</a>" in home


def test_teaser_strips_machine_notice_markdown_and_truncates_on_word_boundary() -> None:
    state = {
        "transcript_markdown": (
            "[Machine Translation] **Bold** words " + ("steady rhythm " * 30) + "tail"
        )
    }
    teaser = render.teaser_text(state)
    assert teaser.startswith("Bold words steady rhythm")
    assert "Machine Translation" not in teaser
    assert teaser.endswith("…")
    assert len(teaser) <= 181
    assert not teaser[:-1].endswith("rhyt")


def test_church_year_grouping_and_calendar_option(tmp_path: Path) -> None:
    assert render.advent_one(2025) == date(2025, 11, 30)
    assert render.church_year_for(date(2025, 11, 29)) == "2024-2025"
    assert render.church_year_for(date(2025, 11, 30)) == "2025-2026"
    assert render.church_year_for(date(2026, 11, 28)) == "2025-2026"

    church = FakeS3()
    make_output(church).publish(make_request(tmp_path))
    assert "years/2025-2026/index.html" in church.objects
    year_page_html = church.objects["years/2025-2026/index.html"].decode()
    assert "<h1>2025\u201326</h1>" in year_page_html

    calendar = FakeS3()
    make_output(calendar, year_grouping="calendar").publish(make_request(tmp_path))
    assert "years/2026/index.html" in calendar.objects


def test_redundant_title_matching_tolerates_sermon_on_and_in_of_wording() -> None:
    assert render.redundant_title("Sermon on Third Sunday of Advent", "Third Sunday in Advent")
    assert render.redundant_title("Sermon in Third Sunday of Advent", "Third Sunday in Advent")
    assert render.redundant_title("Third Sunday in Advent", "third sunday in advent")
    assert not render.redundant_title("Third Sunday in Advent", "Third Sunday of Advent")
    assert not render.redundant_title("Life in Christ", "Life of Christ")
    assert not render.redundant_title("Law and Gospel", "Third Sunday in Advent")


def test_redundant_legacy_title_normalized_to_none_on_import(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.import_external_sermons(
        [
            import_item(
                title="Sermon for Third Sunday of Advent",
                occasion="Third Sunday in Advent",
                url=None,
                size=None,
                mime=None,
            )
        ]
    )
    state = state_objects(store)[0]
    assert state["metadata"]["title"] is None
    assert state["slug"].startswith("2015-03-01-third-sunday-in-advent")
    page = store.objects[state["canonical_path"] + "index.html"].decode()
    assert "<h1>Sermon for Third Sunday in Advent</h1>" in page
    assert "../../../occasions/third-sunday-in-advent/" in page
    home = store.objects["index.html"].decode()
    assert "data-audio-src" not in home
    feed = store.objects["feed.xml"].decode()
    assert "<title>Third Sunday in Advent</title>" not in feed  # text-only sermons are not in RSS


def test_blank_title_falls_back_to_occasion_and_rss_title() -> None:
    output = make_output(FakeS3())
    state = {
        "publication_key": "key-1",
        "canonical_path": "sermons/2008/x/",
        "service_date": "2008-01-01",
        "first_published_at": "2008-01-01T12:00:00+00:00",
        "metadata": {"title": None, "occasion": "Circumcision and Name of Jesus"},
        "audio": {
            "external": True,
            "url": "https://files.example.org/a.mp3",
            "size": 1,
            "mime": "audio/mpeg",
        },
    }
    feed = render.feed_xml(output.options, [state]).decode()
    assert "<title>Sermon for Circumcision and Name of Jesus</title>" in feed


def test_topics_browse_pages_and_catalog_links(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:service-1:archive",
            topics=("Hope", "Law and Gospel"),
        )
    )
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:service-2:archive",
            title="Second Sermon",
            service_date=date(2026, 11, 8),
            topics=("Hope",),
        )
    )
    assert "topics/index.html" in store.objects
    assert "topics/hope/index.html" in store.objects
    assert "topics/law-and-gospel/index.html" in store.objects
    index = store.objects["topics/index.html"].decode()
    assert index.index("Hope") < index.index("Law and Gospel")
    catalog = json.loads(store.objects["catalog.json"])
    first = next(row for row in catalog["sermons"] if row["title"] == "Great Expectations")
    assert first["topics"] == ["Hope", "Law and Gospel"]
    assert first["topic_links"][0]["url"].endswith("/topics/hope/")
    manifest = json.loads(store.objects["search/index.json"])
    assert "hope" in manifest["vocabulary"]


def test_search_js_orders_by_date_and_uses_deferred_audio(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path))
    script_key = next(
        key
        for key in store.objects
        if key.startswith("assets/search/search-") and key.endswith(".js")
    )
    script = store.objects[script_key].decode()
    assert 'document.createElement("audio")' in script
    assert 'sharedAudio.preload = "none"' in script
    assert 'audio.setAttribute("src", src)' in script
    assert "dateB.localeCompare(dateA)" in script
    assert 'class="play-button"' in script
    assert "data-audio-src" in script
    assert "<audio" not in store.objects["index.html"].decode()


def test_scripture_browse_pages_from_prior_generation_are_pruned(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, key="georg:test:service-1:archive"))
    manifest = json.loads(store.objects["_meta/build.json"])
    store.objects["scripture/john-3-16-17/index.html"] = b"legacy scripture page"
    manifest["objects"]["scripture/john-3-16-17/index.html"] = "obsolete"
    store.objects["_meta/build.json"] = json.dumps(manifest).encode()

    output.publish(make_request(tmp_path, key="georg:test:service-2:archive", title="Second"))

    assert "scripture/john-3-16-17/index.html" not in store.objects
    assert "scripture/john-3-16-17/index.html" in store.deletes
    assert "scripture/index.html" not in store.objects
    assert not any(key.startswith("scripture/") for key in store.objects)


def test_scripture_nav_removed_and_search_invites_references(tmp_path: Path) -> None:
    store = FakeS3()
    make_output(store).publish(make_request(tmp_path))
    home = store.objects["index.html"].decode()
    nav = home[home.index('class="site-nav"') : home.index("</nav>")]
    assert "scripture/index.html" not in nav
    search = store.objects["search/index.html"].decode()
    assert "Isaiah 40:5-10" in search
    assert "Matthew 11" in search
    assert "Romans" in search
    assert "book, chapter, verse, or range" in search


def test_combined_scripture_renders_individual_search_links(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(
        make_request(
            tmp_path,
            scripture=("Isaiah 40:1-11, Matthew 11:2-11",),
        )
    )
    state = state_objects(store)[0]
    assert state["metadata"]["scripture"] == ["Isaiah 40:1-11", "Matthew 11:2-11"]
    page = store.objects[state["canonical_path"] + "index.html"].decode()
    assert 'href="../../../search/#q=Isaiah%2040%3A1-11"' in page
    assert 'href="../../../search/#q=Matthew%2011%3A2-11"' in page
    assert "Isaiah 40:1-11, Matthew 11:2-11" not in page

    catalog = json.loads(store.objects["catalog.json"])
    sermon = catalog["sermons"][0]
    assert sermon["scripture"] == ["Isaiah 40:1-11", "Matthew 11:2-11"]
    assert [link["label"] for link in sermon["scripture_links"]] == [
        "Isaiah 40:1-11",
        "Matthew 11:2-11",
    ]
    assert sermon["scripture_links"][0]["url"].endswith("/search/#q=Isaiah%2040%3A1-11")
    assert sermon["scripture_ranges"] == [[23040001, 23040011], [40011002, 40011011]]


def test_same_book_comma_list_stays_one_rendered_reference(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, scripture=("John 3:16, 18",)))
    state = state_objects(store)[0]
    assert state["metadata"]["scripture"] == ["John 3:16, 18"]
    catalog = json.loads(store.objects["catalog.json"])
    assert catalog["sermons"][0]["scripture_ranges"] == [
        [43003016, 43003016],
        [43003018, 43003018],
    ]


def test_generated_title_keeps_clickable_occasion_in_metadata(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.import_external_sermons(
        [
            import_item(
                title="Sermon for Third Sunday of Advent",
                occasion="Third Sunday in Advent",
                url=None,
                size=None,
                mime=None,
            )
        ]
    )
    state = state_objects(store)[0]
    page = store.objects[state["canonical_path"] + "index.html"].decode()
    assert "<h1>Sermon for Third Sunday in Advent</h1>" in page
    assert 'href="../../../occasions/third-sunday-in-advent/"' in page
    home = store.objects["index.html"].decode()
    assert '<h2 class="entry-title"><a' in home
    assert "Sermon for Third Sunday in Advent" in home
    assert 'href="occasions/third-sunday-in-advent/"' in home


def test_display_title_fallbacks_are_descriptive() -> None:
    assert render.display_title({"metadata": {"occasion": "Easter"}})[0] == "Sermon for Easter"
    assert render.display_title({"metadata": {"scripture": ["John 3:16"]}})[0] == (
        "Sermon for John 3:16"
    )
    assert render.display_title({"metadata": {}, "service_date": "2026-11-01"})[0] == (
        "Sermon on November 1, 2026"
    )
    assert render.display_title({"metadata": {}})[0] == "Sermon"


def test_search_js_contains_scripture_overlap_and_query_parameter_support(
    tmp_path: Path,
) -> None:
    store = FakeS3()
    make_output(store).publish(make_request(tmp_path))
    script_key = next(
        key
        for key in store.objects
        if key.startswith("assets/search/search-") and key.endswith(".js")
    )
    script = store.objects[script_key].decode()
    assert "parseReferences(input.value)" in script
    assert "rangesOverlap" in script
    assert "scripture_ranges" in script
    assert "URLSearchParams(window.location.search)" in script
    assert "scriptureIds.push(id)" in script


def test_generated_search_js_passes_node_syntax_check(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = tmp_path / "search.js"
    from georg.modules.outputs.static_archive.search import search_js

    script.write_bytes(search_js())
    subprocess.run([node, "--check", str(script)], check=True, capture_output=True)


def test_latest_json_includes_absolute_metadata_links(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(
        make_request(
            tmp_path,
            occasion="First Sunday in Advent",
            scripture=("Isaiah 40:1-11, Matthew 11:2-11",),
        )
    )
    sermon = read_latest(store)["sermon"]
    assert sermon["preacher_url"] == "https://sermons.example.org/preachers/jane-doe/"
    assert sermon["occasion_url"] == (
        "https://sermons.example.org/occasions/first-sunday-in-advent/"
    )
    assert sermon["year_url"] == "https://sermons.example.org/years/2025-2026/"
    assert sermon["scripture"] == ["Isaiah 40:1-11", "Matthew 11:2-11"]
    assert sermon["scripture_links"] == [
        {
            "label": "Isaiah 40:1-11",
            "url": "https://sermons.example.org/search/#q=Isaiah%2040%3A1-11",
        },
        {
            "label": "Matthew 11:2-11",
            "url": "https://sermons.example.org/search/#q=Matthew%2011%3A2-11",
        },
    ]


def test_generated_search_js_functionally_matches_overlapping_ranges(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    from georg.modules.outputs.static_archive.search import search_js

    docs = [
        {
            "slug": "overlap-a",
            "display_title": "Overlap A",
            "service_date": "2026-01-01",
            "scripture_ranges": [[23040001, 23040011]],
            "url": "/a",
        },
        {
            "slug": "overlap-b",
            "display_title": "Overlap B",
            "service_date": "2026-01-02",
            "scripture_ranges": [[23040010, 23040030]],
            "url": "/b",
        },
        {
            "slug": "other",
            "display_title": "Other",
            "service_date": "2026-01-03",
            "scripture_ranges": [[23041001, 23041010]],
            "url": "/c",
        },
        {
            "slug": "matthew",
            "display_title": "Matthew Sermon",
            "service_date": "2026-01-04",
            "scripture_ranges": [[40011002, 40011011]],
            "url": "/d",
        },
        {
            "slug": "acts",
            "display_title": "Acts Sermon",
            "service_date": "2026-01-05",
            "scripture_ranges": [[44002014, 44002014], [44002022, 44002036]],
            "url": "/e",
        },
        {
            "slug": "preacher-john",
            "display_title": "A sermon by John Smith",
            "preacher": "John Smith",
            "service_date": "2026-01-06",
            "scripture_ranges": [],
            "url": "/f",
        },
        {
            "slug": "gospel-john",
            "display_title": "Gospel John Sermon",
            "service_date": "2026-01-07",
            "scripture_ranges": [[43003016, 43003018]],
            "url": "/g",
        },
        {
            "slug": "first-john",
            "display_title": "First John Sermon",
            "service_date": "2026-01-08",
            "scripture_ranges": [[62003016, 62003024]],
            "url": "/h",
        },
        {
            "slug": "psalm-superscription",
            "display_title": "Psalm Superscription Sermon",
            "service_date": "2026-01-09",
            "scripture_ranges": [[19051000, 19051002]],
            "url": "/i",
        },
    ]
    for index in range(25):
        docs.append(
            {
                "slug": f"extra-overlap-{index}",
                "display_title": f"Extra Overlap {index}",
                "service_date": f"2027-01-{index + 1:02d}",
                "scripture_ranges": [[23040001, 23040011]],
                "url": f"/extra-{index}",
            }
        )
    for doc in docs:
        doc.setdefault("scripture_links", [])
        doc.setdefault("topic_links", [])
    catalog_json = json.dumps({"sermons": docs})
    harness = (
        r"""
const input = {value:"", handlers:{}, addEventListener:function(type, fn){this.handlers[type]=fn;}};
const results = {innerHTML:""};
const audio = {preload:null, paused:true, addEventListener:function(){},
  setAttribute:function(k,v){this[k]=v;}, getAttribute:function(k){return this[k]||null;},
  play:function(){return {catch:function(){}}}, pause:function(){this.paused=true;}};
globalThis.document = {
  createElement:function(){return audio;}, addEventListener:function(){},
  getElementById:function(id){
    return id==="search-input"?input:(id==="search-results"?results:null);
  }
};
globalThis.window = {location:{search:"?q=" + encodeURIComponent("Isaiah 40:5-10")}};
const catalog = """
        + catalog_json
        + r""";
const preacherId = catalog.sermons.findIndex(function(doc){return doc.slug==="preacher-john";});
const gospelJohnId = catalog.sermons.findIndex(function(doc){return doc.slug==="gospel-john";});
const firstJohnId = catalog.sermons.findIndex(function(doc){return doc.slug==="first-john";});
globalThis.fetch = function(url){
  let payload;
  if (url.includes("catalog.json")) {
    payload = catalog;
  } else if (url.includes("search/index.json")) {
    payload = {
      vocabulary:{john:"aa", "3":"aa", "16":"aa"},
      chunks:{aa:"assets/search/aa.json"},
      documents:catalog.sermons.length
    };
  } else {
    payload = {postings:{
      john:[[preacherId,1],[gospelJohnId,1],[firstJohnId,1]],
      "3":[[gospelJohnId,1],[firstJohnId,1]],
      "16":[[gospelJohnId,1],[firstJohnId,1]]
    }};
  }
  return Promise.resolve({ok:true,json:function(){return Promise.resolve(payload)}});
};
"""
        + search_js().decode()
        + r"""
function wait(ms){return new Promise(function(resolve){setTimeout(resolve,ms);});}
async function check(query, expected, forbidden) {
  input.value = query;
  input.handlers.input();
  await wait(230);
  expected.forEach(function(text){
    if(!results.innerHTML.includes(text)) {
      throw new Error(query+" missing "+text+": "+results.innerHTML);
    }
  });
  (forbidden||[]).forEach(function(text){
    if(results.innerHTML.includes(text)) {
      throw new Error(query+" matched "+text+": "+results.innerHTML);
    }
  });
}
(async function(){
  await wait(30);
  if (!results.innerHTML.includes("Overlap A")) throw new Error("initial q missing overlap A");
  if (!results.innerHTML.includes("Overlap B")) throw new Error("initial q missing overlap B");
  if (results.innerHTML.includes("Other")) throw new Error("initial q matched a disjoint range");
  if (!(results.innerHTML.indexOf("Overlap B") < results.innerHTML.indexOf("Overlap A"))) {
    throw new Error("overlap rows are not newest first");
  }
  await check("Mt 11:2-3", ["Matthew Sermon"], ["Overlap A"]);
  await check("isaiah 40:1\u201311", ["Overlap A", "Overlap B"], ["Matthew Sermon"]);
  await check("Acts 2:14a, 22-36", ["Acts Sermon"], ["Overlap A"]);
  await check("John", ["A sermon by John Smith"], ["Overlap A"]);
  await check(
    "John 3:16",
    ["Gospel John Sermon"],
    ["First John Sermon", "A sermon by John Smith"]
  );
  await check(
    "John 3.16",
    ["Gospel John Sermon"],
    ["First John Sermon", "A sermon by John Smith"]
  );
  await check(
    "John 3. 16",
    ["Gospel John Sermon"],
    ["First John Sermon", "A sermon by John Smith"]
  );
  await check(
    "John 3 16",
    ["Gospel John Sermon"],
    ["First John Sermon", "A sermon by John Smith"]
  );
  await check(
    "Psalm 51:1",
    ["Psalm Superscription Sermon"],
    ["Overlap A"]
  );
  await check("Romans", [], ["Overlap A"]);
  console.log("overlap-search-ok");
})().catch(function(error){ console.error(error); process.exitCode = 1; });
"""
    )
    script = tmp_path / "overlap-search-harness.js"
    script.write_text(harness)
    completed = subprocess.run(
        [node, str(script)], check=False, capture_output=True, text=True, timeout=10
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout
    assert "overlap-search-ok" in completed.stdout


def test_latest_json_metadata_links_are_null_or_empty_without_optional_metadata(
    tmp_path: Path,
) -> None:
    store = FakeS3()
    output = make_output(store)
    output.import_external_sermons(
        [
            import_item(
                title=None,
                preacher=None,
                occasion=None,
                scripture=(),
                service_date=date(2015, 3, 1),
                url=None,
                size=None,
                mime=None,
            )
        ]
    )
    sermon = read_latest(store)["sermon"]
    assert sermon["preacher_url"] is None
    assert sermon["occasion_url"] is None
    assert sermon["year_url"] == "https://sermons.example.org/years/2014-2015/"
    assert sermon["scripture"] == []
    assert sermon["scripture_links"] == []

    undated = json.loads(
        render.latest_json(
            output.options,
            [
                {
                    "publication_key": "undated",
                    "canonical_path": "sermons/undated/x/",
                    "metadata": {},
                }
            ],
        )
    )["sermon"]
    assert undated["year_url"] is None


def test_search_indexes_generated_headings() -> None:
    from georg.modules.outputs.static_archive.search import build_chunks

    _chunks, vocabulary = build_chunks(
        [
            {
                "slug": "untitled",
                "metadata": {"occasion": "Unindexed Occasion"},
                "summary": "",
                "transcript_markdown": "",
            }
        ]
    )
    assert "sermon" in vocabulary
    assert "for" in vocabulary


def test_occasion_modifiers_subparts_and_combined_events_fold_to_base_groups() -> None:
    from georg.modules.outputs.static_archive.occasions import canonical_occasion_group

    assert canonical_occasion_group("Christmas Eve (early)") == "Christmas Eve"
    assert canonical_occasion_group("Christmas Eve (late)") == "Christmas Eve"
    assert canonical_occasion_group("Sixth Sunday of Easter (Youth Confirmation)") == (
        "Sixth Sunday of Easter"
    )
    assert canonical_occasion_group("Trinity Sunday (with Youth Confirmation)") == (
        "The Holy Trinity"
    )
    assert canonical_occasion_group("Good Friday Tenebrae") == "Good Friday"
    assert canonical_occasion_group("Good Friday Tre Ore 1") == "Good Friday"
    assert canonical_occasion_group("Good Friday Tre Ore 7") == "Good Friday"
    assert canonical_occasion_group("Midweek Lenten Service - Evening") == (
        "Midweek Lenten Service"
    )
    assert canonical_occasion_group("Midweek Lenten Service \u2013 Evening") == (
        "Midweek Lenten Service"
    )
    assert canonical_occasion_group("Midweek Lenten Service: Evening") == ("Midweek Lenten Service")
    assert (
        canonical_occasion_group(
            "Twelfth Sunday after Pentecost, Installation and Commissioning of Teachers"
        )
        == "Twelfth Sunday after Pentecost"
    )
    assert (
        canonical_occasion_group("The Day of Pentecost; Ordination of a Pastor")
        == "The Day of Pentecost"
    )


def test_church_year_occasion_ordering_is_liturgical_not_alphabetical() -> None:
    labels = {
        "advent-3": "Third Sunday in Advent",
        "advent-1": "First Sunday in Advent",
        "christmas-eve": "Christmas Eve",
        "epiphany": "The Epiphany of Our Lord",
        "pre-lent": "Septuagesima",
        "lent": "Ash Wednesday",
        "holy-week": "Good Friday",
        "easter": "The Resurrection of Our Lord",
        "easter-6": "Sixth Sunday of Easter",
        "ascension": "The Ascension of Our Lord",
        "pentecost": "The Day of Pentecost",
        "trinity": "The Holy Trinity",
        "pentecost-12": "Twelfth Sunday after Pentecost",
        "pentecost-2": "Second Sunday after Pentecost",
        "last": "Last Sunday of the Church Year",
    }
    sections = render.sectioned_occasion_keys(tuple(labels), labels)
    assert len(sections) == 1
    ordered = [labels[key] for key in sections[0][1]]
    expected = [
        "First Sunday in Advent",
        "Third Sunday in Advent",
        "Christmas Eve",
        "The Epiphany of Our Lord",
        "Septuagesima",
        "Ash Wednesday",
        "Good Friday",
        "The Resurrection of Our Lord",
        "Sixth Sunday of Easter",
        "The Ascension of Our Lord",
        "The Day of Pentecost",
        "The Holy Trinity",
        "Second Sunday after Pentecost",
        "Twelfth Sunday after Pentecost",
        "Last Sunday of the Church Year",
    ]
    assert ordered == expected


def test_church_year_interleaves_fixed_days_in_liturgical_sequence() -> None:
    from georg.modules.outputs.static_archive.occasions import occasion_section, occasion_sort_key

    assert (
        occasion_sort_key("Sixth Sunday of Easter")[1]
        < occasion_sort_key("The Ascension of Our Lord")[1]
    )
    assert (
        occasion_sort_key("The Ascension of Our Lord")[1]
        < occasion_sort_key("Seventh Sunday of Easter")[1]
    )
    assert (
        occasion_sort_key("Sunday after the Ascension")[1]
        == occasion_sort_key("Seventh Sunday of Easter")[1]
    )
    assert (
        occasion_sort_key("First Sunday after Christmas")[1]
        < occasion_sort_key("Circumcision and Name of Jesus")[1]
    )
    assert (
        occasion_sort_key("Circumcision and Name of Jesus")[1]
        < occasion_sort_key("Second Sunday after Christmas")[1]
    )
    assert occasion_section("Twenty-sixth Sunday after Trinity") == 1
    assert occasion_section("Twenty-seventh Sunday after Trinity") == 1


def test_builtin_calendar_occasion_names_use_liturgical_sections() -> None:
    from georg.modules.outputs.static_archive.occasions import occasion_section, occasion_sort_key

    assert occasion_section("Holy Saturday") == 1
    assert occasion_sort_key("Holy Saturday")[:2] == (1, 575)
    assert occasion_section("The Holy Innocents, Martyrs") == 2
    assert occasion_sort_key("The Holy Innocents, Martyrs")[:2] == (2, 30)
    assert occasion_sort_key("St. Stephen, Martyr")[:2] == (2, 20)
    assert occasion_sort_key("St. James of Jerusalem, Brother of Jesus and Martyr")[:2] == (2, 270)


def test_reformation_all_saints_and_thanksgiving_order_in_church_year() -> None:
    from georg.modules.outputs.static_archive.occasions import (
        occasion_browse_groups,
        occasion_section,
        occasion_sort_key,
    )

    assert occasion_section("Reformation Day") == 1
    assert occasion_section("All Saints' Day") == 1
    assert occasion_section("Thanksgiving Eve") == 1
    assert occasion_section("Thanksgiving Day") == 1
    assert occasion_section("Memorial Service: Commemoration of Jane Example") == 3
    assert occasion_browse_groups(
        "Twelfth Sunday after Pentecost, Installation and Commissioning of a Pastor"
    ) == ("Twelfth Sunday after Pentecost", "Installation and Commissioning of a Pastor")
    assert occasion_browse_groups("Thanksgiving Day, Memorial Service for Jane Example") == (
        "Thanksgiving Day",
        "Memorial Service for Jane Example",
    )
    assert occasion_browse_groups("Christmas Eve - Early") == ("Christmas Eve",)
    assert occasion_browse_groups("Easter Day - 8:00 AM") == ("Easter Day",)
    assert (
        occasion_sort_key("Twenty-sixth Sunday after Pentecost")
        < occasion_sort_key("Reformation Day")
        < occasion_sort_key("All Saints' Day")
        < occasion_sort_key("Third-Last Sunday of the Church Year")
        < occasion_sort_key("Last Sunday of the Church Year")
        < occasion_sort_key("Thanksgiving Eve")
        < occasion_sort_key("Thanksgiving Day")
    )


def test_combined_occasion_indexes_under_both_church_year_and_special_services(
    tmp_path: Path,
) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:combined-dual:archive",
            title="Dual Occasion Sermon",
            occasion="Twelfth Sunday after Pentecost, Installation of Pastor Example",
            service_date=date(2018, 8, 12),
        )
    )
    index = store.objects["occasions/index.html"].decode()
    assert "Twelfth Sunday after Pentecost" in index
    assert "Installation of Pastor Example" in index
    assert "occasions/twelfth-sunday-after-pentecost/index.html" in store.objects
    assert "occasions/installation-of-pastor-example/index.html" in store.objects


def test_no_audio_sermon_row_renders_play_button_spacer() -> None:
    from georg.modules.outputs.static_archive.search import search_js
    from georg.modules.outputs.static_archive.theme import theme_css

    opts = StaticArchiveOptions(
        bucket="archive",
        base_url="https://sermons.example.org",
        church_name="Example Church",
        archive_title="Example Church Sermons",
        accent="#9e4c37",
    )
    row = render.sermon_entry_html(
        opts,
        {
            "publication_key": "georg:test:text-only:archive",
            "service_date": "2020-01-05",
            "slug": "2020-01-05-text-only",
            "canonical_path": "sermons/2020/2020-01-05-text-only/",
            "metadata": {"title": "Text Only Sermon"},
        },
        "",
    )
    assert '<span class="play-button-spacer" aria-hidden="true"></span>' in row
    assert "play-button-spacer" in search_js().decode()
    assert ".play-button-spacer" in theme_css(opts)


def test_feast_special_and_funeral_sections_order_and_fallback() -> None:
    labels = {
        "reformation": "Reformation Day",
        "andrew": "St. Andrew",
        "annunciation": "The Annunciation of Our Lord",
        "thanksgiving": "Thanksgiving Day",
        "peter": "Confession of St. Peter",
        "unknown-saint": "St. Example the Confessor",
        "workshop": "A Media Workshop",
        "funeral-a": "Funeral for John Example",
        "memorial": "Memorial Service for Jane Example",
    }
    sections = render.sectioned_occasion_keys(tuple(labels), labels)
    assert [heading for heading, _keys in sections] == [
        "Church Year",
        "Feasts, Festivals & Commemorations",
        "Special Services",
    ]
    assert [labels[key] for key in sections[0][1]] == [
        "Reformation Day",
        "Thanksgiving Day",
    ]
    feast_order = [labels[key] for key in sections[1][1]]
    assert feast_order == [
        "St. Andrew",
        "Confession of St. Peter",
        "The Annunciation of Our Lord",
        "St. Example the Confessor",
    ]
    assert [labels[key] for key in sections[2][1]] == [
        "A Media Workshop",
        "Funeral for John Example",
        "Memorial Service for Jane Example",
    ]

    only_special = render.sectioned_occasion_keys(("workshop",), labels)
    assert only_special == (("", ("workshop",)),)


def test_occasion_index_uses_section_headings_and_liturgical_order(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    occasions = [
        ("georg:test:ordering-workshop:archive", "A Media Workshop", date(2026, 1, 4)),
        ("georg:test:ordering-reformation:archive", "Reformation Day", date(2026, 10, 31)),
        ("georg:test:ordering-andrew:archive", "St. Andrew, Apostle", date(2026, 11, 30)),
        ("georg:test:ordering-advent:archive", "First Sunday in Advent", date(2026, 11, 29)),
        ("georg:test:ordering-funeral:archive", "Funeral for John Example", date(2026, 2, 1)),
    ]
    for index, (key, occasion, service_date) in enumerate(occasions):
        output.publish(
            make_request(
                tmp_path,
                key=key,
                title=f"Ordering Sermon {index}",
                occasion=occasion,
                service_date=service_date,
            )
        )
    index = store.objects["occasions/index.html"].decode()
    assert "<h2>Church Year</h2>" in index
    assert "<h2>Feasts, Festivals &amp; Commemorations</h2>" in index
    assert "<h2>Special Services</h2>" in index
    assert "Funerals &amp; Memorial Services" not in index
    assert index.index("First Sunday in Advent") < index.index("Reformation Day")
    assert index.index("Reformation Day") < index.index("St. Andrew, Apostle")
    assert index.index("St. Andrew, Apostle") < index.index("A Media Workshop")
    assert index.index("A Media Workshop") < index.index("Funeral for John Example")


def test_occasion_index_with_only_custom_series_is_flat(tmp_path: Path) -> None:
    store = FakeS3()
    make_output(store).publish(
        make_request(tmp_path, occasion="A Media Workshop", title="Workshop Sermon")
    )
    index = store.objects["occasions/index.html"].decode()
    assert "A Media Workshop" in index
    assert "<h2>Special Services</h2>" not in index
    assert "<h2>Church Year</h2>" not in index


def test_folded_occasions_preserve_full_labels_and_link_to_base_group(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:christmas-early:archive",
            title="Early Christmas Sermon",
            occasion="Christmas Eve (early)",
            service_date=date(2025, 12, 24),
        )
    )
    output.publish(
        make_request(
            tmp_path,
            key="georg:test:christmas-late:archive",
            title="Late Christmas Sermon",
            occasion="Christmas Eve (late)",
            service_date=date(2025, 12, 24),
        )
    )
    assert "occasions/christmas-eve/index.html" in store.objects
    redirect = store.objects["occasions/christmas-eve-early/index.html"].decode()
    assert 'content="0; url=../christmas-eve/"' in redirect
    assert 'href="../christmas-eve/"' in redirect
    assert 'name="robots" content="noindex"' in redirect

    home = store.objects["index.html"].decode()
    assert "Christmas Eve (early)" in home
    assert "Christmas Eve (late)" in home
    assert 'href="occasions/christmas-eve/">Christmas Eve (early)</a>' in home

    state_key = next(
        key
        for key in store.objects
        if key.startswith("_meta/publications/") and b"christmas-early" in store.objects[key]
    )
    state = json.loads(store.objects[state_key])
    page = store.objects[state["canonical_path"] + "index.html"].decode()
    assert 'href="../../../occasions/christmas-eve/">Christmas Eve (early)</a>' in page

    catalog = json.loads(store.objects["catalog.json"])
    early = next(row for row in catalog["sermons"] if row["title"] == "Early Christmas Sermon")
    assert early["occasion"] == "Christmas Eve (early)"
    assert early["occasion_url"] == "https://sermons.example.org/occasions/christmas-eve/"

    latest = read_latest(store)["sermon"]
    assert latest["occasion"] in {"Christmas Eve (early)", "Christmas Eve (late)"}
    assert latest["occasion_url"] == "https://sermons.example.org/occasions/christmas-eve/"


def test_normalized_metadata_leaves_entity_cleanup_to_upstream_importers() -> None:
    raw_title = "Fish &amp; Bread"
    raw_occasion = "Eve of the Circumcision &amp; Name of Jesus"
    meta = render.normalized_metadata(
        {
            "title": raw_title,
            "preacher": "Rev. Example",
            "occasion": raw_occasion,
            "topics": ["Law &amp; Gospel"],
        }
    )
    assert meta["title"] == raw_title
    assert meta["occasion"] == raw_occasion
    assert meta["topics"] == ["Law &amp; Gospel"]

    clean_occasion = "Eve of the Circumcision & Name of Jesus"
    assert render.slugify(clean_occasion) == "eve-of-the-circumcision-name-of-jesus"


def test_normalize_state_does_not_rewrite_transcript_artifacts() -> None:
    transcript = "[Machine Transcription] First&#13;\n\nSecond\rparagraph."
    state = render.normalize_state(
        {
            "canonical_path": "sermons/2026/x/",
            "metadata": {},
            "transcript_markdown": transcript,
        }
    )
    assert state["transcript_markdown"] == transcript


# --- WEB Scripture text (data bundle, lookup, rendering, latest.json) ---


def sermon_page_html(store: FakeS3) -> str:
    key = next(k for k in store.objects if k.startswith("sermons/") and k.endswith("index.html"))
    return store.objects[key].decode()


def test_web_data_bundle_complete_and_clean() -> None:
    from georg.modules.outputs.static_archive.scripture import CANONICAL_BOOKS, CHAPTER_COUNTS
    from georg.modules.outputs.static_archive.scripture_text import _load_web

    bible = _load_web()
    assert len(bible) == 66
    for number, _name in enumerate(CANONICAL_BOOKS, start=1):
        assert str(number) in bible, f"missing book {number}"
        chapters = bible[str(number)]
        assert len(chapters) == CHAPTER_COUNTS[number - 1], f"book {number} chapter count"
        for chapter in chapters.values():
            assert chapter, "empty chapter"
            for text in chapter.values():
                assert text.strip()
                assert "\\" not in text and "|" not in text and "*" not in text
    spot_checks = {
        (1, 1, 1): "In the beginning, God created the heavens and the earth.",
        (19, 23, 1): "The LORD is my shepherd",
        (23, 40, 1): "Comfort",
        (40, 1, 1): "genealogy of Jesus Christ",
        (43, 3, 16): "God so loved the world",
        (45, 8, 1): "no condemnation",
        (65, 1, 1): "Jude",
        (66, 22, 21): "Amen",
    }
    for (book, chapter, verse), fragment in spot_checks.items():
        assert fragment in bible[str(book)][str(chapter)][str(verse)]


def test_web_lookup_reference_forms() -> None:
    from georg.modules.outputs.static_archive.scripture_text import lookup_reference

    single = lookup_reference("John 3:16")
    assert single is not None and len(single.verses) == 1
    assert single.verses[0].chapter == 3 and single.verses[0].verse == 16
    assert "God so loved the world" in single.verses[0].text
    assert single.translation == "WEB"

    chapter = lookup_reference("Psalm 23")
    assert chapter is not None and len(chapter.verses) == 6
    assert "The LORD is my shepherd" in chapter.verses[0].text

    verse_range = lookup_reference("Isaiah 40:1-11")
    assert verse_range is not None and len(verse_range.verses) == 11
    assert verse_range.verses[0].verse == 1 and verse_range.verses[-1].verse == 11

    comma_list = lookup_reference("John 3:16, 18")
    assert comma_list is not None
    assert [v.verse for v in comma_list.verses] == [16, 18]

    cross_chapter = lookup_reference("Genesis 1:26-2:3")
    assert cross_chapter is not None
    assert cross_chapter.verses[0].chapter == 1 and cross_chapter.verses[0].verse == 26
    assert cross_chapter.verses[-1].chapter == 2 and cross_chapter.verses[-1].verse == 3

    jude = lookup_reference("Jude 1-5")
    assert jude is not None and len(jude.verses) == 5
    assert all(v.chapter == 1 for v in jude.verses)

    philemon = lookup_reference("Philemon 4-7")
    assert philemon is not None and len(philemon.verses) == 4
    assert philemon.verses[0].verse == 4


def test_web_lookup_skips_whole_books_and_huge_ranges() -> None:
    from georg.modules.outputs.static_archive.scripture_text import (
        MAX_PASSAGE_VERSES,
        lookup_reference,
    )

    assert lookup_reference("Genesis") is None
    assert lookup_reference("Romans") is None
    assert lookup_reference("Psalm 119") is None  # 176 verses > 150
    assert lookup_reference("Matthew 5-7") is not None  # 111 verses within budget
    over = lookup_reference("Matthew 5-9")  # 183 verses > 150
    assert over is None
    assert lookup_reference("John 3:16", max_verses=MAX_PASSAGE_VERSES) is not None


def test_web_lookup_passages_multiple_and_unparseable() -> None:
    from georg.modules.outputs.static_archive.scripture_text import lookup_passages

    passages = lookup_passages(("Isaiah 40:1-11; Matthew 11:2-11",))
    assert [p.reference for p in passages] == ["Isaiah 40:1-11", "Matthew 11:2-11"]
    assert lookup_passages(("not a reference",)) == []
    assert lookup_passages(None) == []
    assert lookup_passages(("Genesis",)) == []


def test_sermon_page_renders_collapsible_scripture_readings(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    html = sermon_page_html(store)
    assert '<section class="scripture-readings">' in html
    assert html.count("<details>") == 1
    assert "<h3>Scripture</h3>" in html
    assert "<ul><li>" not in html
    assert (
        '<summary>John 3:16-17 <span class="muted">(WEB)</span> '
        '<a class="scripture-more" href="../../../search/#q=John%203%3A16-17" '
        'aria-label="More sermons on John 3:16-17">More sermons</a></summary>'
    ) in html
    assert '<sup class="verse-num">16</sup>' in html
    assert "God so loved the world" in html
    assert "World English Bible (Public Domain)" in html
    # readings render above the audio player
    assert html.index("scripture-readings") < html.index("audio-player")


def test_sermon_page_mixed_resolved_and_unresolvable_scripture(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, scripture=("John 3:16-17", "Genesis")))
    html = sermon_page_html(store)
    assert '<section class="scripture-readings">' in html
    assert html.count("<details>") == 1
    assert 'href="../../../search/#q=John%203%3A16-17"' in html
    assert (
        '<p class="scripture-link-only"><a href="../../../search/#q=Genesis">Genesis</a></p>'
        in html
    )
    assert "<ul>" not in html


def test_search_js_redirects_index_html_and_reads_hash_query(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    from georg.modules.outputs.static_archive.search import search_js

    js = search_js().decode()
    harness = (
        """
async function runWithLocation(loc, headOk) {
  let replaced = null;
  globalThis.window = {
    location: {
      protocol: loc.protocol || "https:",
      pathname: loc.pathname || "/",
      search: loc.search || "",
      hash: loc.hash || "",
      replace: function(target) { replaced = target; }
    }
  };
  const input = {value: "", addEventListener: function() {}};
  const results = {innerHTML: ""};
  globalThis.document = {
    createElement: function() { return {addEventListener: function() {}}; },
    addEventListener: function() {},
    getElementById: function(id) {
      return id === "search-input" ? input : (id === "search-results" ? results : null);
    }
  };
  globalThis.fetch = function(url, opts) {
    if (opts && opts.method === "HEAD") {
      return Promise.resolve({ok: headOk !== false});
    }
    return Promise.resolve({ok: true, json: function() { return Promise.resolve({}); }});
  };
  (new Function("""
        + json.dumps(js)
        + """))();
  await new Promise(function(resolve) { setTimeout(resolve, 10); });
  return {replaced, inputValue: input.value};
}
(async function() {
  const r1 = await runWithLocation({pathname: "/index.html"}, true);
  if (r1.replaced !== "/") throw new Error("root redirect failed: " + r1.replaced);
  const r2 = await runWithLocation({pathname: "/sermons/2025/test/index.html"}, true);
  if (r2.replaced !== "/sermons/2025/test/") {
    throw new Error("sermon redirect failed: " + r2.replaced);
  }
  const r3 = await runWithLocation(
    {pathname: "/search/index.html", search: "?q=Philippians%204%3A4-7"},
    true
  );
  if (r3.replaced !== "/search/#q=Philippians%204%3A4-7") {
    throw new Error("search query redirect failed: " + r3.replaced);
  }
  const rNoRewrite = await runWithLocation({pathname: "/sermons/2025/test/index.html"}, false);
  if (rNoRewrite.replaced !== null) {
    throw new Error("redirected when directory URL 404s: " + rNoRewrite.replaced);
  }
  const r4 = await runWithLocation({pathname: "/search/", hash: "#q=Philippians%204%3A4-7"}, true);
  if (r4.replaced !== null) throw new Error("clean path redirected unexpectedly: " + r4.replaced);
  if (r4.inputValue !== "Philippians 4:4-7") {
    throw new Error("hash query not read: " + r4.inputValue);
  }
  console.log("redirect-and-hash-ok");
})().catch(function(err) { console.error(err); process.exitCode = 1; });
"""
    )
    script = tmp_path / "redirect-harness.js"
    script.write_text(harness)
    completed = subprocess.run(
        [node, str(script)], check=False, capture_output=True, text=True, timeout=10
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout
    assert "redirect-and-hash-ok" in completed.stdout


def test_sermon_page_skips_unresolvable_references(tmp_path: Path) -> None:
    store = FakeS3()
    output = make_output(store)
    output.publish(make_request(tmp_path, scripture=("Genesis",)))
    html = sermon_page_html(store)
    assert "scripture-readings" not in html


def test_sermon_page_scripture_text_none_opt_out(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path, scripture_text="none")
    html = sermon_page_html(store)
    assert "scripture-readings" not in html
    assert "<details>" not in html


def test_latest_json_includes_scripture_passages(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    sermon = read_latest(store)["sermon"]
    passages = sermon["scripture_passages"]
    assert len(passages) == 1
    passage = passages[0]
    assert passage["reference"] == "John 3:16-17"
    assert passage["translation"] == "WEB"
    assert [v["verse"] for v in passage["verses"]] == [16, 17]
    assert "God so loved the world" in passage["text"]
    assert passage["verses"][0]["chapter"] == 3


def test_latest_json_scripture_passages_empty_when_disabled(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path, scripture_text="none")
    sermon = read_latest(store)["sermon"]
    assert sermon["scripture_passages"] == []


def test_web_bundle_uses_updated_lord_edition() -> None:
    from georg.modules.outputs.static_archive.scripture_text import lookup_reference

    psalm = lookup_reference("Psalm 23:1")
    assert psalm is not None
    assert psalm.text.startswith("The LORD is my shepherd")
    assert "Yahweh" not in psalm.text
    assert "Psalm by David" not in psalm.text

    psalm119 = lookup_reference("Psalm 119:8")
    assert psalm119 is not None
    assert "BETH" not in psalm119.text

    song = lookup_reference("Song of Solomon 1:4")
    assert song is not None
    assert "They are right to love you." in song.text


def test_web_lookup_gapped_chapter_keeps_final_verses() -> None:
    from georg.modules.outputs.static_archive.scripture_text import lookup_reference

    # WEB Acts 8 omits the textual-variant verse 37; a reading ending at verse 40
    # must not drop it just because the chapter holds fewer than 40 verse entries.
    passage = lookup_reference("Acts 8:26-40")
    assert passage is not None
    assert passage.verses[-1].verse == 40
    assert all(v.verse != 37 for v in passage.verses)


def test_web_lookup_lettered_range_endpoint() -> None:
    from georg.modules.outputs.static_archive.scripture_text import lookup_reference

    passage = lookup_reference("John 1:29-42a")
    assert passage is not None
    assert passage.verses[0].verse == 29
    assert passage.verses[-1].verse == 42


def test_web_lookup_budget_counts_only_present_verses() -> None:
    from georg.modules.outputs.static_archive.scripture_text import lookup_reference

    # Exactly 150 WEB verses (Acts 8:37 is absent); the omitted verse number must
    # not count against the budget.
    passage = lookup_reference("Acts 5:7-8:40")
    assert passage is not None and len(passage.verses) == 150
    assert lookup_reference("Acts 5:6-8:40") is None  # 151 verses


def test_search_js_syncs_play_button_across_rerenders_and_guards_stale_searches() -> None:
    from georg.modules.outputs.static_archive.search import search_js

    js = search_js().decode()
    assert "var searchSeq = 0;" in js
    assert "if (seq !== searchSeq) return;" in js
    assert "syncPlayingButton();" in js
    assert 'sharedAudio.addEventListener("pause"' in js
    assert 'sharedAudio.addEventListener("play"' in js


def test_play_button_css_reserves_width_for_pause_label() -> None:
    from georg.modules.outputs.static_archive.theme import theme_css

    css = theme_css(
        StaticArchiveOptions(
            bucket="archive",
            base_url="https://sermons.example.org",
            church_name="Example Church",
            archive_title="Example Church Sermons",
            accent="#9e4c37",
        )
    )
    assert "min-width: 4.5rem;" in css
    assert "text-align: center;" in css


def test_feed_xml_includes_itunes_artwork_category_author_and_new_feed_url() -> None:
    import xml.etree.ElementTree as ET

    options = StaticArchiveOptions(
        bucket="archive",
        base_url="https://sermons.example.org",
        church_name="Example Church",
        archive_title="Example Church Sermons",
        accent="#9e4c37",
        feed_author="Example Church, Austin, TX",
        feed_artwork_url="https://sermons.example.org/assets/podcast-artwork.jpg",
        feed_owner_name="Example Church, Austin, TX",
        feed_owner_email="podcast@example.org",
        feed_keywords="lutheran, christian, sermons",
        feed_migration_mode=True,
    )
    raw = render.feed_xml(options, []).decode()
    ET.fromstring(raw)  # valid XML
    assert "<itunes:author>Example Church, Austin, TX</itunes:author>" in raw
    assert "<itunes:explicit>false</itunes:explicit>" in raw
    assert '<itunes:image href="https://sermons.example.org/assets/podcast-artwork.jpg"/>' in raw
    assert "<url>https://sermons.example.org/assets/podcast-artwork.jpg</url>" in raw
    assert (
        '<itunes:category text="Religion &amp; Spirituality">'
        '<itunes:category text="Christianity"/></itunes:category>'
    ) in raw
    assert "<itunes:keywords>lutheran, christian, sermons</itunes:keywords>" in raw
    assert (
        "<itunes:owner><itunes:name>Example Church, Austin, TX</itunes:name>"
        "<itunes:email>podcast@example.org</itunes:email></itunes:owner>"
    ) in raw
    assert "<itunes:new-feed-url>https://sermons.example.org/feed.xml</itunes:new-feed-url>" in raw


def test_feed_xml_resolves_relative_artwork_url_against_base() -> None:
    options = StaticArchiveOptions(
        bucket="archive",
        base_url="https://sermons.example.org",
        church_name="Example Church",
        archive_title="Example Church Sermons",
        accent="#9e4c37",
        feed_artwork_url="/assets/cover.jpg",
    )
    raw = render.feed_xml(options, []).decode()
    assert '<itunes:image href="https://sermons.example.org/assets/cover.jpg"/>' in raw
    assert "<url>https://sermons.example.org/assets/cover.jpg</url>" in raw


def test_feed_xml_custom_category_does_not_inherit_christianity_subcategory() -> None:
    options = StaticArchiveOptions(
        bucket="archive",
        base_url="https://sermons.example.org",
        church_name="Example Church",
        archive_title="Example Church Sermons",
        accent="#9e4c37",
        feed_category="Education",
    )
    raw = render.feed_xml(options, []).decode()
    assert '<itunes:category text="Education"/>' in raw
    assert "Christianity" not in raw


def test_self_hosted_main_site_typography_and_icon_parity(tmp_path: Path) -> None:
    body_font = b"wOF2" + b"body-font".ljust(44, b"\x00")
    heading_font = b"wOF2" + b"heading-font".ljust(44, b"\x00")
    body_path = tmp_path / "body.woff2"
    heading_path = tmp_path / "heading.woff2"
    favicon_path = tmp_path / "favicon.png"
    touch_path = tmp_path / "touch.png"
    body_path.write_bytes(body_font)
    heading_path.write_bytes(heading_font)
    favicon_path.write_bytes(make_rgba_logo_png(transparent=False, light=False))
    touch_path.write_bytes(make_rgba_logo_png(transparent=False, light=True))

    store = FakeS3()
    output = make_output(
        store,
        background="#f3ecdf",
        body_font_family="Source Serif 4",
        heading_font_family="Inter Display",
        body_font_size_px=17,
        body_woff2_path=str(body_path),
        heading_woff2_path=str(heading_path),
        favicon_path=str(favicon_path),
        apple_touch_icon_path=str(touch_path),
    )
    output.publish(make_request(tmp_path))

    font_keys = sorted(key for key in store.objects if key.startswith("assets/branding/font-"))
    assert len(font_keys) == 2
    assert all(key.endswith(".woff2") for key in font_keys)
    assert all(store.cache_control[key].endswith("immutable") for key in font_keys)
    body_key = next(key for key in font_keys if store.objects[key] == body_font)
    heading_key = next(key for key in font_keys if store.objects[key] == heading_font)

    theme_key = next(key for key in store.objects if key.startswith("assets/theme/"))
    css = store.objects[theme_key].decode()
    assert css.count("@font-face") == 2
    assert "font-family: 'Source Serif 4';" in css
    assert "font-family: 'Inter Display';" in css
    assert f'url("../branding/{body_key.rsplit("/", 1)[-1]}") format("woff2")' in css
    assert f'url("../branding/{heading_key.rsplit("/", 1)[-1]}") format("woff2")' in css
    assert "font-family: 'Source Serif 4', Georgia" in css
    assert "font-family: 'Inter Display', Georgia" in css
    assert "font-size: 17px;" in css
    assert ".transcript" in css and "background: var(--background);" in css
    assert "--surface: #f6f3ed;" not in css  # warm paper derives a harmonious tint

    index = store.objects["index.html"].decode()
    assert 'rel="icon"' in index
    assert 'rel="apple-touch-icon"' in index
    assert "assets/branding/favicon-" in index
    assert "assets/branding/apple-touch-icon-" in index


def test_same_body_and_heading_font_family_emits_one_font_face() -> None:
    from georg.modules.outputs.static_archive.theme import theme_css

    options = StaticArchiveOptions(
        bucket="archive",
        base_url="https://sermons.example.org",
        church_name="Example Church",
        archive_title="Sermons",
        accent="#354f8c",
        body_font_family="Inter",
        heading_font_family="Inter",
    )
    css = theme_css(
        options,
        body_woff2_url="../branding/font-body.woff2",
        heading_woff2_url="../branding/font-heading.woff2",
    )
    assert css.count("@font-face") == 1
    assert "font-heading.woff2" not in css


def test_discovered_font_options_are_sanitized() -> None:
    base = {
        "bucket": "archive",
        "base_url": "https://sermons.example.org",
        "church_name": "Example Church",
        "archive_title": "Sermons",
        "accent": "#354f8c",
    }
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        StaticArchiveOptions.model_validate({**base, "body_font_family": "Bad;behavior:url(x)"})
    with pytest.raises(pydantic.ValidationError):
        StaticArchiveOptions.model_validate({**base, "body_font_size_px": 30})


def test_rebuild_backfills_missing_audio_durations_once_and_emits_integer_seconds() -> None:
    store = FakeS3()
    probed: list[tuple[bytes, str]] = []

    def fake_prober(data: bytes, suffix: str) -> int | None:
        probed.append((data, suffix))
        return 1_065_400

    output = make_output(store, duration_prober=fake_prober)
    output.import_external_sermons(
        [
            import_item(
                legacy_id="legacy-1",
                url="https://sermons.example.org/audio/legacy-1.mp3",
                key="audio/legacy-1.mp3",
                duration_ms=None,
            ),
            import_item(
                legacy_id="legacy-known",
                url="https://sermons.example.org/audio/legacy-known.mp3",
                key="audio/legacy-known.mp3",
                duration_ms=900_000,
            ),
            import_item(
                legacy_id="legacy-missing",
                url="https://sermons.example.org/audio/legacy-missing.mp3",
                key="audio/legacy-missing.mp3",
                duration_ms=None,
            ),
        ]
    )
    assert probed == []

    store.objects["audio/legacy-1.mp3"] = b"fake-mp3-bytes-1"
    store.objects["audio/legacy-missing.mp3"] = b""  # empty/unprobeable

    output.rebuild()
    assert probed == [(b"fake-mp3-bytes-1", ".mp3")]

    feed = store.objects["feed.xml"].decode()
    assert "<itunes:duration>1065</itunes:duration>" in feed
    assert "<itunes:duration>900</itunes:duration>" in feed

    states = {s["legacy_id"]: s for s in state_objects(store)}
    assert states["legacy-1"]["audio"]["duration_ms"] == 1_065_400
    assert states["legacy-known"]["audio"]["duration_ms"] == 900_000
    assert states["legacy-missing"]["audio"]["duration_ms"] is None

    # Second rebuild does not re-probe the already-persisted duration.
    probed.clear()
    output.rebuild()
    assert probed == []


def test_rebuild_rescans_states_after_duration_probe(tmp_path: Path) -> None:
    store = FakeS3()
    published_during_probe = False

    def prober_with_publish(data: bytes, suffix: str) -> int | None:
        nonlocal published_during_probe
        if not published_during_probe:
            published_during_probe = True
            output.publish(make_request(tmp_path, key="georg:test:concurrent:archive"))
        return 1_065_400

    output = make_output(store, duration_prober=prober_with_publish)
    output.import_external_sermons(
        [
            import_item(
                legacy_id="legacy-probed",
                url="https://sermons.example.org/audio/legacy-probed.mp3",
                key="audio/legacy-probed.mp3",
                duration_ms=None,
            )
        ]
    )
    store.objects["audio/legacy-probed.mp3"] = b"fake-mp3-bytes"

    output.rebuild()

    catalog = json.loads(store.objects["catalog.json"])
    assert len(catalog["sermons"]) == 2
    assert any(
        key.startswith("sermons/2026/2026-11-01-great-expectations/") for key in store.objects
    )


def test_rebuild_duration_backfill_handles_csv_replaced_url_and_concurrent_edit() -> None:
    store = FakeS3()
    probed_bytes: list[bytes] = []

    output = make_output(store)
    output.import_external_sermons(
        [
            import_item(
                legacy_id="csv-no-key",
                url="https://sermons.example.org/audio/csv-no-key.mp3",
                key=None,
                duration_ms=None,
            ),
            import_item(
                legacy_id="replaced-external",
                url="https://other-host.example.org/audio/new.mp3",
                key="audio/old-stale.mp3",
                duration_ms=None,
            ),
            import_item(
                legacy_id="legacy-host-same-key",
                url="https://media.legacy.example.org/audio/legacy-host.mp3",
                key="audio/legacy-host.mp3",
                duration_ms=None,
            ),
            import_item(
                legacy_id="concurrent-edit",
                title="Old Title",
                url="https://sermons.example.org/audio/concurrent.mp3",
                key="audio/concurrent.mp3",
                duration_ms=None,
            ),
        ]
    )

    store.objects["audio/csv-no-key.mp3"] = b"csv-audio"
    store.objects["audio/old-stale.mp3"] = b"stale-audio"
    store.objects["audio/legacy-host.mp3"] = b"legacy-host-audio"
    store.objects["audio/concurrent.mp3"] = b"concurrent-audio"

    def prober_with_concurrent_edit(data: bytes, suffix: str) -> int | None:
        probed_bytes.append(data)
        if data == b"concurrent-audio":
            # Simulate a concurrent import correcting metadata while probing runs.
            for k, raw in list(store.objects.items()):
                if k.startswith("_meta/publications/") and k.endswith(".json"):
                    st = json.loads(raw)
                    if st.get("legacy_id") == "concurrent-edit":
                        st["metadata"]["title"] = "Corrected Title"
                        store.objects[k] = json.dumps(st).encode()
        return 720_000

    output2 = make_output(store, duration_prober=prober_with_concurrent_edit)
    output2.rebuild()

    # CSV import without key was probed; replaced external URL did NOT probe stale key.
    assert b"csv-audio" in probed_bytes
    assert b"legacy-host-audio" in probed_bytes
    assert b"stale-audio" not in probed_bytes

    states = {s["legacy_id"]: s for s in state_objects(store)}
    assert states["csv-no-key"]["audio"]["duration_ms"] == 720_000
    assert states["legacy-host-same-key"]["audio"]["duration_ms"] == 720_000
    assert states["replaced-external"]["audio"]["duration_ms"] is None
    assert states["concurrent-edit"]["audio"]["duration_ms"] == 720_000
    assert states["concurrent-edit"]["metadata"]["title"] == "Corrected Title"


BULLETIN = b"%PDF-1.4 fake bulletin bytes for tests"


def make_bulletin_artifact(tmp_path: Path, data: bytes = BULLETIN) -> ArtifactRef:
    path = tmp_path / "bulletin.pdf"
    path.write_bytes(data)
    return ArtifactRef(
        path=path,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        mime="application/pdf",
    )


def publish_with_bulletin_options(
    store: FakeS3, tmp_path: Path, *, with_artifact: bool, **options: Any
) -> StaticArchiveOutput:
    output = make_output(store, **options)
    request = make_request(tmp_path)
    if with_artifact:
        request.files["bulletin_pdf"] = make_bulletin_artifact(tmp_path)
    output.publish(request)
    return output


def test_bulletin_pdf_disabled_by_default(tmp_path: Path) -> None:
    store = FakeS3()
    publish_with_bulletin_options(store, tmp_path, with_artifact=True)
    assert not any(key.startswith("assets/bulletins/") for key in store.objects)
    html = next(
        store.objects[key].decode()
        for key in store.objects
        if key.startswith("sermons/") and key.endswith("index.html")
    )
    assert "Download Bulletin" not in html
    latest = json.loads(store.objects["latest.json"])
    assert latest["sermon"]["bulletin_url"] is None


def test_bulletin_pdf_enabled_publishes_and_renders(tmp_path: Path) -> None:
    store = FakeS3()
    output = publish_with_bulletin_options(
        store, tmp_path, with_artifact=True, include_bulletin_pdf=True
    )
    sha = hashlib.sha256(BULLETIN).hexdigest()
    key = f"assets/bulletins/{sha}.pdf"
    assert store.objects[key] == BULLETIN
    assert store.content_types[key] == "application/pdf"
    assert "immutable" in store.cache_control[key]

    html = next(
        store.objects[k].decode()
        for k in store.objects
        if k.startswith("sermons/") and k.endswith("index.html")
    )
    assert "Download Bulletin (PDF)" in html
    url = f"https://sermons.example.org/{key}"
    assert f'href="{url}"' in html

    latest = json.loads(store.objects["latest.json"])
    assert latest["sermon"]["bulletin_url"] == url

    state_key = next(k for k in store.objects if k.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert state["bulletin_pdf"]["sha256"] == sha
    assert state["bulletin_pdf"]["bytes"] == len(BULLETIN)
    assert state["bulletin_pdf"]["url"] == url

    # rebuild() preserves the bulletin metadata and re-renders the link.
    output.rebuild()
    state_after = json.loads(store.objects[state_key])
    assert state_after["bulletin_pdf"] == state["bulletin_pdf"]
    html_after = next(
        store.objects[k].decode()
        for k in store.objects
        if k.startswith("sermons/") and k.endswith("index.html")
    )
    assert "Download Bulletin (PDF)" in html_after

    # A republish without a bulletin artifact preserves the published bulletin.
    output.publish(make_request(tmp_path))
    state_republished = json.loads(store.objects[state_key])
    assert state_republished["bulletin_pdf"]["sha256"] == sha


def test_bulletin_pdf_enabled_without_artifact(tmp_path: Path) -> None:
    store = FakeS3()
    output = publish_with_bulletin_options(
        store, tmp_path, with_artifact=False, include_bulletin_pdf=True
    )
    assert output.publication_is_current("georg:test:service-1:archive")
    assert not any(key.startswith("assets/bulletins/") for key in store.objects)
    html = next(
        store.objects[key].decode()
        for key in store.objects
        if key.startswith("sermons/") and key.endswith("index.html")
    )
    assert "Download Bulletin" not in html
    latest = json.loads(store.objects["latest.json"])
    assert latest["sermon"]["bulletin_url"] is None


def test_bulletin_pdf_disabled_hides_link_but_preserves_state(tmp_path: Path) -> None:
    store = FakeS3()
    publish_with_bulletin_options(store, tmp_path, with_artifact=True, include_bulletin_pdf=True)
    state_key = next(k for k in store.objects if k.startswith("_meta/publications/"))

    # Rebuilding with the option disabled renders no link...
    disabled = make_output(store)
    disabled.rebuild()
    html = next(
        store.objects[k].decode()
        for k in store.objects
        if k.startswith("sermons/") and k.endswith("index.html")
    )
    assert "Download Bulletin" not in html
    latest = json.loads(store.objects["latest.json"])
    assert latest["sermon"]["bulletin_url"] is None

    # ...and republishing while disabled preserves the stored metadata, so
    # re-enabling the option restores the link without a new artifact.
    disabled.publish(make_request(tmp_path))
    state = json.loads(store.objects[state_key])
    assert state["bulletin_pdf"]["sha256"] == hashlib.sha256(BULLETIN).hexdigest()

    reenabled = make_output(store, include_bulletin_pdf=True)
    reenabled.rebuild()
    html = next(
        store.objects[k].decode()
        for k in store.objects
        if k.startswith("sermons/") and k.endswith("index.html")
    )
    assert "Download Bulletin (PDF)" in html


def test_bulletin_url_follows_base_url_change(tmp_path: Path) -> None:
    store = FakeS3()
    publish_with_bulletin_options(store, tmp_path, with_artifact=True, include_bulletin_pdf=True)
    moved = make_output(store, include_bulletin_pdf=True, base_url="https://archive.example.org")
    moved.rebuild()
    sha = hashlib.sha256(BULLETIN).hexdigest()
    html = next(
        store.objects[k].decode()
        for k in store.objects
        if k.startswith("sermons/") and k.endswith("index.html")
    )
    assert f'href="https://archive.example.org/assets/bulletins/{sha}.pdf"' in html
    latest = json.loads(store.objects["latest.json"])
    assert (
        latest["sermon"]["bulletin_url"]
        == f"https://archive.example.org/assets/bulletins/{sha}.pdf"
    )


# ----- embeddable latest-sermon widget and activity tracking -----------------


def test_embed_objects_published_under_managed_embed_prefix(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    latest_js = store.objects.get("embed/latest.js")
    latest_html = store.objects.get("embed/latest.html")
    assert latest_js is not None
    assert latest_html is not None
    assert is_managed_archive_key("embed/latest.js")
    assert is_managed_archive_key("embed/latest.html")


def test_embed_widget_inherits_host_typography_and_colors(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    js = store.objects["embed/latest.js"].decode()
    assert "font-family:inherit" in js
    assert "color:inherit" in js
    assert "line-height:inherit" in js
    assert "background:transparent" in js
    assert "color-mix(in srgb, currentColor 14%, transparent)" in js
    assert "--georg-accent" in js
    assert "--georg-surface" in js
    assert "--georg-border" in js
    assert "--georg-radius" in js
    assert "data-variant" in js
    assert "data-georg-latest" in js


def test_embed_widget_xss_safe_dom_construction(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    js = store.objects["embed/latest.js"].decode()
    assert "innerHTML" not in js
    assert "textContent" in js
    assert "createElement" in js
    assert "https://" in js and "http://" in js  # URL validation allows http(s)/root-relative
    assert "data-georg-source" in js
    assert "embed" in js


def test_embed_widget_bakes_archive_base_and_fetches_latest_json(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    js = store.objects["embed/latest.js"].decode()
    assert '"https://sermons.example.org"' in js
    assert "/latest.json" in js
    assert "data-src" in js


def test_embed_iframe_fallback_uses_archive_theme(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    html = store.objects["embed/latest.html"].decode()
    assert "../assets/theme/theme-" in html
    assert 'src="latest.js"' in html
    assert "data-georg-latest" in html
    assert "variant" in html and "minimal" in html
    assert "transparent" in html


def test_default_configuration_emits_zero_analytics(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    assert "assets/activity.js" not in store.objects
    for key in list(store.list_keys("")):
        if not key.endswith((".html", ".js")):
            continue
        content = store.get(key)
        if content is None:
            continue
        text = content.decode(errors="replace")
        assert "umami" not in text, key
        assert "plausible" not in text, key
        assert "sendBeacon" not in text, key
    widget = store.objects["embed/latest.js"].decode()
    assert "ACTIVITY_URL = null" in widget


def test_sermon_page_player_carries_tracking_attributes(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    page_key = next(key for key in store.list_keys("sermons/") if key.endswith("index.html"))
    html = store.get(page_key).decode()  # type: ignore[union-attr]
    assert 'data-georg-sermon-key="georg:test:service-1:archive"' in html
    assert 'data-georg-sermon-title="Great Expectations"' in html
    assert 'data-georg-sermon-date="2026-11-01"' in html
    assert 'data-georg-source="archive"' in html


def test_listing_play_buttons_carry_tracking_attributes(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path)
    html = store.objects["index.html"].decode()
    assert "data-georg-sermon-key" in html
    assert 'data-georg-source="archive"' in html
    js_key = next(key for key in store.list_keys("assets/search/") if key.endswith(".js"))
    search_js = store.get(js_key).decode()  # type: ignore[union-attr]
    assert "data-georg-sermon-key" in search_js


def test_umami_injects_provider_script_and_activity(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path, analytics_provider="umami", analytics_site_id="uuid-1234")
    html = store.objects["index.html"].decode()
    assert "https://cloud.umami.is/script.js" in html
    assert 'data-website-id="uuid-1234"' in html
    assert "assets/activity.js" in html
    activity = store.objects["assets/activity.js"].decode()
    assert "umami" in activity
    assert "window.umami.track" in activity
    assert "sermon_play" in activity
    assert "sermon_engaged" in activity
    assert "sermon_milestone" in activity


def test_umami_custom_host(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(
        store,
        tmp_path,
        analytics_provider="umami",
        analytics_site_id="uuid-1234",
        analytics_endpoint_url="https://stats.example.org",
    )
    html = store.objects["index.html"].decode()
    assert "https://stats.example.org/script.js" in html


def test_plausible_injects_provider_script_and_activity(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path, analytics_provider="plausible", analytics_site_id="example.org")
    html = store.objects["index.html"].decode()
    assert "https://plausible.io/js/script.js" in html
    assert 'data-domain="example.org"' in html
    activity = store.objects["assets/activity.js"].decode()
    assert "window.plausible" in activity


def test_beacon_uses_sendbeacon_without_external_script(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(
        store,
        tmp_path,
        analytics_provider="beacon",
        analytics_endpoint_url="https://analytics.example.org/collect",
    )
    html = store.objects["index.html"].decode()
    assert "umami" not in html
    assert "plausible" not in html
    assert "assets/activity.js" in html
    activity = store.objects["assets/activity.js"].decode()
    assert "https://analytics.example.org/collect" in activity
    assert "navigator.sendBeacon" in activity
    assert "keepalive" in activity
    assert "page_view" in activity
    widget = store.objects["embed/latest.js"].decode()
    assert "assets/activity.js" in widget


def test_activity_tracker_engagement_measured_by_active_time(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(
        store,
        tmp_path,
        analytics_provider="beacon",
        analytics_endpoint_url="https://analytics.example.org/collect",
    )
    activity = store.objects["assets/activity.js"].decode()
    assert "state.active += delta" in activity
    assert "state.active >= 30" in activity
    assert "element.seeking" in activity
    # Progress is keyed per sermon (surviving shared-player sermon switches),
    # engagement/milestones require a real first play, and beacon page URLs
    # never carry query strings or fragments with visitor search terms.
    assert "states[key]" in activity
    assert "if (!state.played) return;" in activity
    assert "window.location.origin + window.location.pathname" in activity
    assert "window.location.href" not in activity
    for percent in ("25", "50", "75", "100"):
        assert percent in activity


def test_analytics_validation_errors() -> None:
    with pytest.raises(ConfigError):
        make_output(FakeS3(), analytics_provider="beacon")
    with pytest.raises(ConfigError):
        make_output(FakeS3(), analytics_provider="umami")
    with pytest.raises(ConfigError):
        make_output(FakeS3(), analytics_provider="plausible")
    with pytest.raises(ConfigError):
        make_output(
            FakeS3(),
            analytics_provider="beacon",
            analytics_endpoint_url="http://insecure.example.org/collect",
        )
    with pytest.raises(ConfigError):
        make_output(
            FakeS3(),
            analytics_provider="beacon",
            analytics_endpoint_url="https://user:pw@analytics.example.org/collect",
        )
    with pytest.raises(ConfigError):
        make_output(FakeS3(), analytics_site_id="uuid-without-provider")


def test_podcast_op3_prefix_rewrites_enclosures(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(store, tmp_path, podcast_op3_prefix=True)
    feed = store.objects["feed.xml"].decode()
    assert 'enclosure url="https://op3.dev/e/sermons.example.org/assets/media/' in feed
    store2 = FakeS3()
    publish_one(store2, tmp_path)
    feed2 = store2.objects["feed.xml"].decode()
    assert "op3.dev" not in feed2


def test_embed_js_and_activity_js_are_mutable_short_ttl(tmp_path: Path) -> None:
    store = FakeS3()
    publish_one(
        store,
        tmp_path,
        analytics_provider="beacon",
        analytics_endpoint_url="https://analytics.example.org/collect",
    )
    assert "immutable" not in store.cache_control["embed/latest.js"]
    assert "immutable" not in store.cache_control["assets/activity.js"]
    assert "immutable" not in store.cache_control["embed/latest.html"]


def test_static_archive_module_boundary_has_no_core_layer_imports() -> None:
    import ast

    root = Path(__file__).parents[3] / "src" / "georg" / "modules" / "outputs" / "static_archive"
    forbidden = ("georg.db", "georg.jobs", "georg.web", "georg.pipeline")
    offenders: list[str] = []
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            offenders.extend(
                f"{path.name}:{name}"
                for name in names
                if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden)
            )
    assert offenders == []
