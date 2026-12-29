# SPDX-License-Identifier: AGPL-3.0-only
"""`OutputTarget` of type "static_archive": a static sermon archive on S3 (ADR 0006).

The module publishes approved sermons as a deterministic static website in an
S3-compatible bucket. S3 is both the publication destination and the module's own
public-state store: per-sermon publication representations live under
`_meta/publications/`, so the module never touches Georg's database and can rebuild
the whole site after local retention cleanup. Immutable assets (audio, branding,
theme CSS, search chunks, search JS) are content-addressed; discovery files are
mutable and replaced in place; CloudFront invalidations cover only changed short-TTL
viewer paths, never immutable media. `rebuild()` and `unpublish()` are additive
capabilities beyond the base `OutputTarget` contract.
"""

import hashlib
import json
import logging
import re
import secrets
import tempfile
import unicodedata
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from pydantic import ValidationError

from georg.core.checks import CheckResult
from georg.core.config import OutputConfig, resolve_secret
from georg.core.errors import ConfigError, ModuleError
from georg.core.types import ArtifactRef, ExternalRef, PublicationRequest
from georg.media import ffmpeg
from georg.modules.outputs.static_archive import embed, render, search
from georg.modules.outputs.static_archive.importing import (
    deterministic_legacy_id,
    is_audio_key,
)
from georg.modules.outputs.static_archive.options import StaticArchiveOptions
from georg.modules.outputs.static_archive.storage import (
    Invalidator,
    ObjectStore,
    ScopedObjectStore,
    default_invalidator,
    default_store,
    is_managed_archive_key,
)
from georg.modules.outputs.static_archive.theme import is_light_transparent_png, theme_css

TYPE_NAME = "static_archive"
STATE_SCHEMA = 1
STATE_SCHEMA_EXTERNAL = 2
STATE_SCHEMA_PHONE_SERVICE = 3
READABLE_STATE_SCHEMAS = frozenset(
    {STATE_SCHEMA, STATE_SCHEMA_EXTERNAL, STATE_SCHEMA_PHONE_SERVICE}
)
BUILD_SCHEMA = 1
GENERATOR_MARKER = "georg.static_archive"
BOUNDARY_ROOT_OBJECTS = (
    "index.html",
    "feed.xml",
    "catalog.json",
    "latest.json",
    "sitemap.xml",
    "robots.txt",
)
IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
MUTABLE_CACHE = "public, max-age=60"
FEED_CACHE = "public, max-age=300"
META_CACHE = "no-store"
INVALIDATION_BATCH_SIZE = 3000
PHONE_CHUNK_MAX_SECONDS = 300
PHONE_CHUNK_MAX_BYTES = 8 * 1024 * 1024
PHONE_PCM_BYTES_PER_SECOND = 32_000
MEDIA_SELECTION_OPTION_FIELDS = (
    "rendition",
    "phone_sermon_rendition",
    "phone_service_rendition",
)
PCM_GENERATION_OPTION_FIELDS = ("phone_stream_pcm",)
BULLETIN_OPTION_FIELDS = ("include_bulletin_pdf",)
VIDEO_OPTION_FIELDS = (
    "include_sermon_video",
    "video_mode",
    "video_rendition",
    "video_bitrate_kbps",
    "video_width",
    "video_height",
    "intro_asset",
    "outro_asset",
    "intro_path",
    "outro_path",
    "draw_overlay_badges",
    "transition_fade_ms",
)
_PHONE_SEGMENT_MARGIN_SECONDS = 0.05
_PHONE_SEGMENT_MIN_SECONDS = 0.05
_SLUG_COLLISION = re.compile(r"^\d{4}-\d{2}-\d{2}-")

HttpGet = Callable[[str, dict[str, str], float], tuple[int, dict[str, str], bytes]]


def _urllib_get(
    url: str, headers: dict[str, str], timeout: float
) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


log = logging.getLogger(__name__)

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".json": "application/json",
    ".txt": "text/plain; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mp3": "audio/mpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


@dataclass(frozen=True)
class Generated:
    """One object in the proposed site generation, keyed prefix-relative."""

    data: bytes
    content_type: str
    immutable: bool
    mutable_cache: str | None = None

    @property
    def cache_control(self) -> str:
        if self.immutable:
            return IMMUTABLE_CACHE
        return self.mutable_cache or MUTABLE_CACHE

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _options_fingerprint(options: StaticArchiveOptions, names: tuple[str, ...]) -> str:
    values = {name: getattr(options, name) for name in names}
    return hashlib.sha256(_json_bytes(values)).hexdigest()


def media_selection_fingerprint(options: StaticArchiveOptions) -> str:
    """Stable fingerprint of options that choose per-sermon source renditions."""
    return _options_fingerprint(options, MEDIA_SELECTION_OPTION_FIELDS)


def pcm_generation_fingerprint(options: StaticArchiveOptions) -> str:
    """Stable fingerprint of options reconcilable from archive-hosted phone media."""
    return _options_fingerprint(options, PCM_GENERATION_OPTION_FIELDS)


def bulletin_option_fingerprint(options: StaticArchiveOptions) -> str:
    """Stable fingerprint of options affecting bulletin artifact publication."""
    return _options_fingerprint(options, BULLETIN_OPTION_FIELDS)


def video_option_fingerprint(options: StaticArchiveOptions) -> str:
    """Stable fingerprint of options affecting sermon-video rendering/publication."""
    return _options_fingerprint(options, VIDEO_OPTION_FIELDS)


def _mime_ext(mime: str) -> str:
    return {
        "audio/mpeg": "mp3",
        "image/png": "png",
        "image/webp": "webp",
        "image/x-icon": "ico",
        "image/vnd.microsoft.icon": "ico",
    }.get(mime, "bin")


@dataclass(frozen=True)
class ExternalSermonImport:
    """One legacy sermon, either text-only or with audio at a public URL (ADR 0007 §3).

    The module never uploads, copies, reads, or deletes referenced audio bytes:
    `key` is informational provenance only, and there is deliberately no sha256.
    """

    legacy_id: str
    """Stable identifier of the legacy object, e.g. its bucket key or URL slug."""
    service_date: date
    title: str | None = None
    url: str | None = None
    """Canonical public audio URL, captured immutably at import time."""
    size: int | None = None
    mime: str | None = None
    preacher: str | None = None
    series: str | None = None
    occasion: str | None = None
    scripture: tuple[str, ...] = ()
    topics: tuple[str, ...] = ()
    summary: str | None = None
    duration_ms: int | None = None
    key: str | None = None
    """Informational provenance key; never written or deleted by the module."""
    transcript_markdown: str | None = None
    published_at: datetime | None = None
    feed_guid: str | None = None


@dataclass(frozen=True)
class LegacyAudioObject:
    """One audio object outside the managed write boundary (ADR 0007 §3.3)."""

    key: str
    size: int | None
    """Byte length from HEAD, or None when the object could not be probed."""


@dataclass(frozen=True)
class PhoneServiceImportResult:
    """Counts from one batch of legacy `YYYY-MM-DD.mp3` service imports."""

    files: int
    uploaded: int
    attached: int
    created: int
    unchanged: int


DurationProber = Callable[[bytes, str], int | None]
PcmTranscoder = Callable[[bytes], bytes]


def _probe_audio_duration_ms(data: bytes, suffix: str = ".mp3") -> int | None:
    """Best-effort audio duration probe using ffprobe; returns None on failure."""
    ext = suffix if suffix.startswith(".") and len(suffix) <= 10 else ".mp3"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as handle:
            handle.write(data)
            tmp_path = Path(handle.name)
        if ext == ".mp3":
            try:
                return ffmpeg.packet_audio_duration_ms(tmp_path)
            except Exception as packet_exc:
                log.warning("static_archive: audio packet probe failed: %s", packet_exc)
        duration_ms = ffmpeg.probe(tmp_path).duration_ms
        return duration_ms if duration_ms > 0 else None
    except Exception as exc:
        log.warning("static_archive: audio duration probe failed: %s", exc)
        return None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _transcode_phone_pcm(data: bytes) -> bytes:
    """Transcode one phone MP3 payload to the streamer's raw PCM interchange format."""
    tmp_path: Path | None = None
    out_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as handle:
            handle.write(data)
            tmp_path = Path(handle.name)
        with tempfile.NamedTemporaryFile(suffix=".pcm", delete=False) as handle:
            out_path = Path(handle.name)
        ffmpeg.transcode_pcm_s16le_16k(tmp_path, out_path)
        return out_path.read_bytes()
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        if out_path is not None:
            out_path.unlink(missing_ok=True)


class StaticArchiveOutput:
    """`OutputTarget` of type "static_archive"."""

    def __init__(
        self,
        config: OutputConfig,
        *,
        store: ObjectStore | None = None,
        invalidator: Invalidator | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        http_get: HttpGet | None = None,
        duration_prober: DurationProber | None = None,
        pcm_transcoder: PcmTranscoder | None = None,
        phone_chunk_max_seconds: int = PHONE_CHUNK_MAX_SECONDS,
        phone_chunk_max_bytes: int = PHONE_CHUNK_MAX_BYTES,
    ) -> None:
        if phone_chunk_max_seconds < 1 or phone_chunk_max_bytes < 1:
            raise ConfigError(f"output {config.name!r}: phone chunk limits must be positive")
        try:
            self.options = StaticArchiveOptions.model_validate(config.options)
        except ValidationError as exc:
            raise ConfigError(f"output {config.name!r}: {exc}") from exc
        opts = self.options
        published_renditions = {opts.rendition}
        for rendition in (opts.phone_sermon_rendition, opts.phone_service_rendition):
            if rendition is not None:
                published_renditions.add(rendition)
        if opts.include_sermon_video:
            published_renditions.add(opts.video_rendition)
        if config.renditions:
            listed = set(config.renditions)
            audio_published_renditions = set(published_renditions)
            if opts.include_sermon_video:
                audio_published_renditions.discard(opts.video_rendition)
            # Existing configurations list only the principal rendition. Newly edited
            # configurations list every configured audio rendition; archive video is
            # output-specific and is requested through the typed video option rather
            # than the global audio rendition list. A TOML configuration may still
            # explicitly list the complete audio+video set.
            valid_rendition_lists = (
                published_renditions,
                audio_published_renditions,
                {opts.rendition},
            )
            if listed not in valid_rendition_lists:
                raise ConfigError(
                    f"output {config.name!r} publishes renditions {sorted(published_renditions)} "
                    f"but lists {list(config.renditions)}"
                )
        self.name = config.name
        self.renditions = frozenset(published_renditions)
        self.required_renditions = frozenset({opts.rendition})
        self.wants_transcript = config.transcript
        self._clock = clock
        self._http_get = http_get or _urllib_get
        self._duration_prober = duration_prober or _probe_audio_duration_ms
        self._pcm_transcoder = pcm_transcoder or _transcode_phone_pcm
        self._phone_chunk_max_seconds = phone_chunk_max_seconds
        self._phone_chunk_max_bytes = phone_chunk_max_bytes
        if store is None:
            store = default_store(
                bucket=resolve_secret(opts.bucket),
                provider=opts.provider,
                region=opts.region,
                endpoint_url=opts.endpoint_url,
                addressing_style=opts.addressing_style,
                auth_mode=opts.auth_mode,
                access_key_id=(resolve_secret(opts.access_key_id) if opts.access_key_id else None),
                secret_access_key=(
                    resolve_secret(opts.secret_access_key) if opts.secret_access_key else None
                ),
            )
        self._store: ObjectStore = ScopedObjectStore(store, opts.prefix)
        if invalidator is None and opts.cloudfront_distribution_id:
            invalidator = default_invalidator(opts.region)
        self._invalidator = invalidator

    # ----- key helpers -------------------------------------------------

    def _key(self, rel: str) -> str:
        return f"{self.options.prefix}{rel}"

    def _rel(self, key: str) -> str | None:
        if key.startswith(self.options.prefix):
            return key[len(self.options.prefix) :]
        return None

    def _state_key(self, publication_key: str) -> str:
        return self._key(f"_meta/publications/{render.state_key_encoded(publication_key)}.json")

    # ----- private service shares ------------------------------------------

    @staticmethod
    def _safe_share_filename(filename: str) -> str:
        """A safe ASCII download filename ending in `.mp4`."""
        basename = Path(filename.replace("\\", "/")).name
        normalized = unicodedata.normalize("NFKD", basename)
        ascii_name = normalized.encode("ascii", "ignore").decode("ascii")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", ascii_name).strip(".-")
        safe = safe[:-4].rstrip(".-") + ".mp4" if safe.lower().endswith(".mp4") else safe + ".mp4"
        return safe if safe != ".mp4" else "service.mp4"

    @staticmethod
    def _validate_share_key(relative_key: str) -> None:
        segments = relative_key.split("/")
        if (
            not relative_key.startswith("share/")
            or relative_key.startswith("/")
            or any(segment in ("", ".", "..") for segment in segments)
        ):
            raise ValueError(f"invalid private share key: {relative_key!r}")

    def _ensure_share_robots(self) -> None:
        """Publish the `/share/` crawler rule before the first private object exists."""
        key = self._key("robots.txt")
        desired = render.robots_txt()
        if self._store.get(key) == desired:
            return
        self._store.put(
            key,
            desired,
            content_type=CONTENT_TYPES[".txt"],
            cache_control=MUTABLE_CACHE,
        )

    def publish_service_share(
        self, mp4_path: Path, filename: str, *, token: str | None = None
    ) -> tuple[str, str]:
        """Stream one private full-service MP4 under an unguessable `share/` key.

        Returns the prefix-relative object key and its absolute URL. The token is
        256 bits of fresh randomness unless a deterministic test supplies one.
        """
        share_token = token or secrets.token_urlsafe(32)
        safe_name = self._safe_share_filename(filename)
        relative_key = f"share/{share_token}/{safe_name}"
        self._validate_share_key(relative_key)
        self._assert_first_write_ownership()
        self._ensure_share_robots()
        self._store.put_file(
            self._key(relative_key),
            mp4_path,
            content_type="video/mp4",
            cache_control="private, no-store",
            content_disposition=f'attachment; filename="{safe_name}"',
        )
        return relative_key, f"{self.options.base}/{relative_key}"

    def revoke_service_share(self, relative_key: str) -> None:
        """Delete one private share object, rejecting keys outside `share/`."""
        self._validate_share_key(relative_key)
        self._store.delete(self._key(relative_key))

    # ----- state ---------------------------------------------------------

    def _read_state(self, publication_key: str) -> dict[str, Any] | None:
        raw = self._store.get(self._state_key(publication_key))
        if raw is None:
            return None
        try:
            state = json.loads(raw)
        except ValueError as exc:
            raise ModuleError(f"{self.name}: corrupt publication state: {exc}") from exc
        if not isinstance(state, dict) or state.get("schema") not in READABLE_STATE_SCHEMAS:
            raise ModuleError(f"{self.name}: unsupported publication state schema")
        return state

    def _write_state(self, publication_key: str, state: dict[str, Any]) -> None:
        self._store.put(
            self._state_key(publication_key),
            _json_bytes(state),
            content_type="application/json",
            cache_control=META_CACHE,
        )

    def _scan_states(self) -> list[dict[str, Any]]:
        """All publication states under this output's prefix; replaces any DB access."""
        prefix = self._key("_meta/publications/")
        states: list[dict[str, Any]] = []
        for key in sorted(self._store.list_keys(prefix)):
            if not key.endswith(".json"):
                continue
            raw = self._store.get(key)
            if raw is None:
                continue
            try:
                state = json.loads(raw)
            except ValueError:
                log.warning("%s: skipping corrupt state object %r", self.name, key)
                continue
            if isinstance(state, dict) and state.get("schema") in READABLE_STATE_SCHEMAS:
                states.append(render.normalize_state(state))
        return states

    def find_existing(self, publication_key: str) -> ExternalRef | None:
        state = self._read_state(publication_key)
        if state is None:
            return None
        url = None
        if state.get("canonical_path"):
            url = render.sermon_url(self.options, state["canonical_path"])
        return ExternalRef(
            target=self.name,
            external_id=self._state_key(publication_key),
            url=url,
        )

    def publication_is_current(self, publication_key: str) -> bool:
        """Whether the target state reflects this output's media-generation options.

        This additive capability lets core keep normal revision idempotency while still
        re-entering the output when options such as `phone_stream_pcm` changed. States
        written before fingerprints existed are judged from their observable media shape,
        so upgrading Georg alone does not invalidate every publication.
        """
        state = self._read_state(publication_key)
        if state is None or state.get("state") != "published":
            return False
        selection_fingerprint = state.get("media_selection_hash")
        generation_fingerprint = state.get("pcm_generation_hash")
        stored_bulletin_option_fingerprint = state.get("bulletin_options_hash")
        stored_video_option_fingerprint = state.get("video_options_hash")
        phone_audio = state.get("phone_audio")
        phone_audio = dict(phone_audio) if isinstance(phone_audio, dict) else {}
        if (
            selection_fingerprint is not None
            and selection_fingerprint != media_selection_fingerprint(self.options)
        ):
            return False
        if (
            generation_fingerprint is not None
            and generation_fingerprint != pcm_generation_fingerprint(self.options)
        ):
            return False
        if (
            stored_bulletin_option_fingerprint is not None
            and stored_bulletin_option_fingerprint != bulletin_option_fingerprint(self.options)
        ):
            return False
        if (
            stored_bulletin_option_fingerprint is None
            and self.options.include_bulletin_pdf
            and not state.get("bulletin_pdf")
        ):
            # States written before this fingerprint existed cannot prove whether the
            # artifact was offered to the output. Republish once; the new fingerprint
            # then prevents a repeating publish loop when no bulletin exists.
            return False
        if (
            stored_video_option_fingerprint is not None
            and stored_video_option_fingerprint != video_option_fingerprint(self.options)
        ):
            return False
        if stored_video_option_fingerprint is None and self.options.include_sermon_video:
            # Pre-video states cannot prove whether the archive video rendition was
            # offered. Republish once; the new fingerprint then prevents a repeating
            # publish loop for audio-only recordings.
            return False
        for entry in phone_audio.values():
            if not isinstance(entry, dict):
                continue
            if not self._phone_entry_matches_pcm_option(entry):
                return False
        return True

    # ----- publish -------------------------------------------------------

    def _verify_artifact(self, artifact: ArtifactRef) -> bytes:
        try:
            data = artifact.path.read_bytes()
        except OSError as exc:
            raise ModuleError(f"{self.name}: cannot read {artifact.path}: {exc}") from exc
        if len(data) != artifact.size:
            raise ModuleError(
                f"{self.name}: {artifact.path} is {len(data)} bytes, expected {artifact.size}"
            )
        digest = hashlib.sha256(data).hexdigest()
        if digest != artifact.sha256:
            raise ModuleError(f"{self.name}: {artifact.path} sha256 mismatch")
        return data

    def _verify_file_artifact(self, artifact: ArtifactRef) -> str:
        """Verify a large artifact by streaming it once; return its SHA-256 hex digest."""
        digest = hashlib.sha256()
        size = 0
        try:
            with artifact.path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    size += len(chunk)
                    digest.update(chunk)
        except OSError as exc:
            raise ModuleError(f"{self.name}: cannot read {artifact.path}: {exc}") from exc
        if size != artifact.size:
            raise ModuleError(
                f"{self.name}: {artifact.path} is {size} bytes, expected {artifact.size}"
            )
        hexdigest = digest.hexdigest()
        if hexdigest != artifact.sha256:
            raise ModuleError(f"{self.name}: {artifact.path} sha256 mismatch")
        return hexdigest

    def _store_video_artifact(self, artifact: ArtifactRef, sha256: str) -> str:
        """Upload immutable archive video when absent; return its prefix-relative key."""
        if artifact.mime != "video/mp4":
            raise ModuleError(
                f"{self.name}: video rendition must be video/mp4, not {artifact.mime!r}"
            )
        video_rel = f"assets/video/{sha256}.mp4"
        head = self._store.head(self._key(video_rel))
        if head is None or head.size != artifact.size:
            self._store.put_file(
                self._key(video_rel),
                artifact.path,
                content_type="video/mp4",
                cache_control=IMMUTABLE_CACHE,
            )
        return video_rel

    def _allocate_slug(self, request: PublicationRequest, states: list[dict[str, Any]]) -> str:
        metadata = render.normalized_metadata(
            {
                "title": request.metadata.title,
                "occasion": request.metadata.occasion,
                "series": request.metadata.series,
            }
        )
        title = (
            metadata.get("title") or metadata.get("occasion") or metadata.get("series") or "sermon"
        )
        base = f"{request.service_date.isoformat()}-{render.slugify(str(title), max_length=40)}"
        taken = {
            s.get("slug") for s in states if s.get("publication_key") != request.publication_key
        }
        if base not in taken:
            return base
        return f"{base}-{render.short_hash(request.publication_key, 6)}"

    def _store_media_artifact(self, artifact: ArtifactRef, data: bytes) -> str:
        """Upload immutable content-addressed media when absent; return its relative key."""
        ext = _mime_ext(artifact.mime)
        media_rel = f"assets/media/{artifact.sha256}.{ext}"
        head = self._store.head(self._key(media_rel))
        if head is None or head.size != artifact.size:
            self._store.put(
                self._key(media_rel),
                data,
                content_type=artifact.mime,
                cache_control=IMMUTABLE_CACHE,
            )
        return media_rel

    def _phone_audio_parts(
        self, data: bytes, mime: str, duration_ms: int | None
    ) -> list[dict[str, Any]]:
        """Ordered in-memory MP3 parts satisfying the phone duration and byte limits."""
        if not data:
            raise ModuleError(f"{self.name}: phone audio is empty")
        if duration_ms is None or duration_ms <= 0:
            raise ModuleError(f"{self.name}: could not verify phone audio duration")
        if len(data) <= self._phone_chunk_max_bytes and (
            duration_ms <= self._phone_chunk_max_seconds * 1000
        ):
            return [
                {
                    "data": data,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                    "mime": mime,
                    "duration_ms": duration_ms,
                }
            ]

        duration_s = duration_ms / 1000
        byte_limited_seconds = int(duration_s * (self._phone_chunk_max_bytes / len(data)) * 0.85)
        duration_limited_seconds = max(
            _PHONE_SEGMENT_MIN_SECONDS,
            self._phone_chunk_max_seconds - _PHONE_SEGMENT_MARGIN_SECONDS,
        )
        segment_seconds = min(duration_limited_seconds, float(byte_limited_seconds))
        segment_seconds = max(_PHONE_SEGMENT_MIN_SECONDS, segment_seconds)

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.mp3"
            source.write_bytes(data)
            attempt = 0
            while True:
                output_dir = Path(temp_dir) / f"segments-{attempt}"
                output_dir.mkdir()
                chunk_paths = ffmpeg.segment_audio_copy(source, output_dir, segment_seconds)
                parts: list[dict[str, Any]] = []
                for chunk_path in chunk_paths:
                    chunk_data = chunk_path.read_bytes()
                    chunk_duration_ms = self._duration_prober(chunk_data, ".mp3")
                    if chunk_duration_ms is None:
                        raise ModuleError(
                            f"{self.name}: could not verify phone audio chunk duration"
                        )
                    parts.append(
                        {
                            "data": chunk_data,
                            "sha256": hashlib.sha256(chunk_data).hexdigest(),
                            "size": len(chunk_data),
                            "mime": mime,
                            "duration_ms": chunk_duration_ms,
                        }
                    )
                max_chunk_ms = self._phone_chunk_max_seconds * 1000
                if all(
                    part["size"] <= self._phone_chunk_max_bytes
                    and int(part["duration_ms"]) <= max_chunk_ms
                    for part in parts
                ):
                    return parts
                if segment_seconds <= _PHONE_SEGMENT_MIN_SECONDS:
                    raise ModuleError(
                        f"{self.name}: minimum phone audio chunk exceeds duration or byte limits"
                    )
                segment_seconds = max(_PHONE_SEGMENT_MIN_SECONDS, segment_seconds * 0.75)
                attempt += 1

    def _write_phone_pcm(self, pcm_data: bytes) -> tuple[dict[str, Any], int]:
        """Upload one immutable PCM object; return its state entry plus write count."""
        if not pcm_data:
            raise ModuleError(f"{self.name}: phone PCM transcode is empty")
        pcm_sha256 = hashlib.sha256(pcm_data).hexdigest()
        pcm_rel = f"assets/media/{pcm_sha256}.pcm"
        uploaded = 0
        head = self._store.head(self._key(pcm_rel))
        if head is None or head.size != len(pcm_data):
            self._store.put(
                self._key(pcm_rel),
                pcm_data,
                content_type="application/octet-stream",
                cache_control=IMMUTABLE_CACHE,
            )
            uploaded += 1
        return (
            {
                "key": pcm_rel,
                "sha256": pcm_sha256,
                "size": len(pcm_data),
                "mime": "application/octet-stream",
                "encoding": "pcm_s16le",
                "sample_rate": 16000,
                "channels": 1,
                "duration_ms": len(pcm_data) * 1000 // PHONE_PCM_BYTES_PER_SECOND,
            },
            uploaded,
        )

    def _store_phone_pcm(self, data: bytes) -> tuple[dict[str, Any], int]:
        """Transcode and upload one immutable PCM object; return entry plus write count."""
        return self._write_phone_pcm(self._pcm_transcoder(data))

    def _store_phone_pcm_parts(self, parts: list[bytes]) -> tuple[dict[str, Any], int]:
        """Transcode ordered source parts independently and concatenate their PCM frames."""
        pcm_parts = []
        for part in parts:
            pcm_part = self._pcm_transcoder(part)
            if not pcm_part:
                raise ModuleError(f"{self.name}: phone PCM transcode is empty")
            pcm_parts.append(pcm_part)
        return self._write_phone_pcm(b"".join(pcm_parts))

    def _phone_entry_source_parts(self, entry: dict[str, Any]) -> list[bytes]:
        """Verified ordered bytes of one archive-hosted phone entry."""
        chunks = entry.get("chunks")
        parts = chunks if isinstance(chunks, list) and chunks else [entry]
        data_parts: list[bytes] = []
        for part in parts:
            if not isinstance(part, dict):
                raise ModuleError(f"{self.name}: malformed phone audio chunk state")
            rel_key = part.get("key")
            if not isinstance(rel_key, str) or not rel_key:
                raise ModuleError(f"{self.name}: phone audio chunk state lacks an object key")
            data = self._store.get(self._key(rel_key))
            if data is None:
                raise ModuleError(f"{self.name}: phone audio object {rel_key!r} is missing")
            size = part.get("size")
            sha256 = part.get("sha256")
            if isinstance(size, int) and len(data) != size:
                raise ModuleError(f"{self.name}: phone audio object {rel_key!r} size mismatch")
            if isinstance(sha256, str) and hashlib.sha256(data).hexdigest() != sha256:
                raise ModuleError(f"{self.name}: phone audio object {rel_key!r} sha256 mismatch")
            data_parts.append(data)
        return data_parts

    def _phone_pcm_reference_available(self, pcm: object) -> bool:
        """Whether one state PCM reference is structurally valid and present in storage."""
        if not isinstance(pcm, dict):
            return False
        key = pcm.get("key")
        sha256 = pcm.get("sha256")
        size = pcm.get("size")
        if not isinstance(key, str) or not key or not isinstance(sha256, str) or not sha256:
            return False
        if key != f"assets/media/{sha256}.pcm":
            return False
        head = self._store.head(self._key(key))
        if head is None:
            return False
        return isinstance(size, int) and head.size == size

    def _phone_entry_matches_pcm_option(self, entry: dict[str, Any]) -> bool:
        """Whether a phone entry's PCM representation is present and matches the option."""
        if not self.options.phone_stream_pcm:
            return "pcm" not in entry
        return self._phone_pcm_reference_available(entry.get("pcm"))

    def _with_phone_pcm(self, entry: dict[str, Any]) -> dict[str, Any]:
        """A phone entry whose PCM representation matches the current option."""
        if not self.options.phone_stream_pcm:
            if "pcm" not in entry:
                return entry
            updated = dict(entry)
            updated.pop("pcm", None)
            return updated
        if self._phone_pcm_reference_available(entry.get("pcm")):
            return entry
        pcm_entry, _uploaded = self._store_phone_pcm_parts(self._phone_entry_source_parts(entry))
        updated = dict(entry)
        updated["pcm"] = pcm_entry
        return updated

    def _store_phone_audio(
        self, data: bytes, mime: str, duration_ms: int | None
    ) -> tuple[dict[str, Any], int]:
        """Chunk and upload phone audio; return state entry plus new object count."""
        if duration_ms is None:
            duration_ms = self._duration_prober(data, ".mp3")
        parts = self._phone_audio_parts(data, mime, duration_ms)
        uploaded = 0
        chunks: list[dict[str, Any]] = []
        for part in parts:
            media_rel = f"assets/media/{part['sha256']}.mp3"
            head = self._store.head(self._key(media_rel))
            if head is None or head.size != part["size"]:
                self._store.put(
                    self._key(media_rel),
                    part["data"],
                    content_type=str(part["mime"]),
                    cache_control=IMMUTABLE_CACHE,
                )
                uploaded += 1
            chunks.append(
                {
                    "key": media_rel,
                    "sha256": part["sha256"],
                    "size": part["size"],
                    "mime": part["mime"],
                    "duration_ms": part["duration_ms"],
                }
            )

        pcm_entry: dict[str, Any] | None = None
        if self.options.phone_stream_pcm:
            pcm_entry, pcm_uploaded = self._store_phone_pcm(data)
            uploaded += pcm_uploaded

        if duration_ms is not None:
            total_duration_ms = duration_ms
        elif all(isinstance(part["duration_ms"], int) for part in parts):
            total_duration_ms = sum(int(part["duration_ms"]) for part in parts)
        else:
            total_duration_ms = None
        first = chunks[0]
        entry: dict[str, Any] = {
            "key": first["key"],
            "sha256": first["sha256"],
            "size": first["size"],
            "mime": mime,
            "duration_ms": total_duration_ms,
            "chunks": chunks,
        }
        if pcm_entry is not None:
            entry["pcm"] = pcm_entry
        return entry, uploaded

    def publish(self, request: PublicationRequest) -> ExternalRef:
        artifact = request.files.get(self.options.rendition)
        if artifact is None:
            raise ModuleError(
                f"{self.name}: publication lacks rendition {self.options.rendition!r}"
            )
        audio_data = self._verify_artifact(artifact)
        now = self._clock().astimezone(UTC).isoformat()

        prior = self._read_state(request.publication_key)
        states = self._scan_states()
        self._assert_first_write_ownership()
        if prior is not None and prior.get("slug"):
            slug = str(prior["slug"])
        else:
            slug = self._allocate_slug(request, states)
        if prior is not None and prior.get("canonical_path"):
            canonical_path = str(prior["canonical_path"])
        else:
            year = request.service_date.isoformat()[:4]
            canonical_path = f"sermons/{year}/{slug}/"

        # Upload immutable audio when absent; content-addressed, so retries are harmless.
        audio_rel = self._store_media_artifact(artifact, audio_data)

        phone_audio = dict((prior or {}).get("phone_audio") or {})
        replaced_phone_slots: set[str] = set()
        for slot, rendition_name in (
            ("sermon", self.options.phone_sermon_rendition),
            ("service", self.options.phone_service_rendition),
        ):
            if rendition_name is None:
                continue
            phone_artifact = request.files.get(rendition_name)
            if phone_artifact is None:
                continue
            phone_data = self._verify_artifact(phone_artifact)
            phone_entry, _uploaded = self._store_phone_audio(
                phone_data, phone_artifact.mime, phone_artifact.duration_ms
            )
            phone_audio[slot] = phone_entry
            replaced_phone_slots.add(slot)
        phone_audio = {
            slot: self._with_phone_pcm(entry)
            if isinstance(entry, dict) and slot not in replaced_phone_slots
            else entry
            for slot, entry in phone_audio.items()
        }

        bulletin_pdf: dict[str, Any] | None = None
        prior_bulletin = (prior or {}).get("bulletin_pdf")
        if isinstance(prior_bulletin, dict) and prior_bulletin:
            # Preserved even when the option is disabled, so re-enabling it later
            # restores the link without a republish of the artifact.
            bulletin_pdf = dict(prior_bulletin)
        if self.options.include_bulletin_pdf:
            bulletin_artifact = request.files.get("bulletin_pdf")
            if bulletin_artifact is not None:
                bulletin_data = self._verify_artifact(bulletin_artifact)
                bulletin_rel = f"assets/bulletins/{bulletin_artifact.sha256}.pdf"
                head = self._store.head(self._key(bulletin_rel))
                if head is None or head.size != bulletin_artifact.size:
                    self._store.put(
                        self._key(bulletin_rel),
                        bulletin_data,
                        content_type="application/pdf",
                        cache_control=IMMUTABLE_CACHE,
                    )
                bulletin_pdf = {
                    "key": bulletin_rel,
                    "url": render.audio_url(self.options, bulletin_rel),
                    "sha256": bulletin_artifact.sha256,
                    "bytes": bulletin_artifact.size,
                }

        video: dict[str, Any] | None = None
        if self.options.include_sermon_video:
            video_artifact = request.files.get(self.options.video_rendition)
            if video_artifact is not None:
                video_sha256 = self._verify_file_artifact(video_artifact)
                video_rel = self._store_video_artifact(video_artifact, video_sha256)
                video = {
                    "key": video_rel,
                    "sha256": video_sha256,
                    "size_bytes": video_artifact.size,
                    "mime": "video/mp4",
                }

        meta = request.metadata
        merged = self._merge_skip(request, prior)
        state: dict[str, Any] = {
            "schema": STATE_SCHEMA,
            "state": "published",
            "publication_key": request.publication_key,
            "slug": slug,
            "canonical_path": canonical_path,
            "service_date": (meta.service_date or request.service_date).isoformat(),
            "metadata": render.normalized_metadata(
                {
                    "title": merged.get("title"),
                    "preacher": merged.get("preacher"),
                    "series": merged.get("series"),
                    "occasion": merged.get("occasion"),
                    "scripture": list(merged.get("scripture") or ()),
                    "topics": list(merged.get("topics") or ()),
                }
            ),
            "summary": merged.get("summary"),
            "transcript_markdown": merged.get("transcript_markdown"),
            "audio": {
                "key": audio_rel,
                "sha256": artifact.sha256,
                "size": artifact.size,
                "mime": artifact.mime,
                "duration_ms": artifact.duration_ms,
            },
            "first_published_at": ((prior or {}).get("first_published_at") or now),
            "updated_at": now,
            "media_selection_hash": media_selection_fingerprint(self.options),
            "pcm_generation_hash": pcm_generation_fingerprint(self.options),
            "bulletin_options_hash": bulletin_option_fingerprint(self.options),
            "video_options_hash": video_option_fingerprint(self.options),
        }
        if phone_audio:
            state["phone_audio"] = phone_audio
        if bulletin_pdf:
            state["bulletin_pdf"] = bulletin_pdf
        if video:
            state["video"] = video
        state["content_hash"] = hashlib.sha256(
            _json_bytes({k: v for k, v in state.items() if k not in ("content_hash", "updated_at")})
        ).hexdigest()
        self._write_state(request.publication_key, state)

        states = [s for s in states if s.get("publication_key") != request.publication_key]
        states.append(state)
        self._build_site(states, states_complete=True, verify_existing=False)
        return ExternalRef(
            target=self.name,
            external_id=self._state_key(request.publication_key),
            url=render.sermon_url(self.options, canonical_path),
            written_at=self._clock().astimezone(UTC),
        )

    def _merge_skip(
        self, request: PublicationRequest, prior: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Current public fields, with reviewer-skipped fields kept from the prior state."""
        meta = request.metadata
        extra_topics = meta.extra.get("topics") or ()
        topics: tuple[str, ...]
        if isinstance(extra_topics, str):
            topics = (extra_topics,)
        elif isinstance(extra_topics, (list, tuple)):
            topics = tuple(str(topic) for topic in extra_topics)
        else:
            topics = ()
        current: dict[str, Any] = {
            "title": meta.title,
            "preacher": meta.preacher,
            "series": meta.series,
            "occasion": meta.occasion,
            "scripture": tuple(meta.scripture),
            "topics": topics,
            "summary": meta.summary,
            "transcript_markdown": request.transcript_markdown,
        }
        if not prior or prior.get("state") != "published" or not request.skip:
            return current
        old_meta = prior.get("metadata") or {}
        old = {
            "title": old_meta.get("title"),
            "preacher": old_meta.get("preacher"),
            "series": old_meta.get("series"),
            "occasion": old_meta.get("occasion"),
            "scripture": tuple(old_meta.get("scripture") or ()),
            "topics": tuple(old_meta.get("topics") or ()),
            "summary": prior.get("summary"),
            "transcript_markdown": prior.get("transcript_markdown"),
        }
        for field in request.skip:
            if field in current:
                current[field] = old.get(field)
        return render.normalized_metadata(current)

    # ----- legacy phone-service import ---------------------------------------

    def phone_service_publication_key(self, service_date: date) -> str:
        """Namespaced publication key of one imported service-only phone recording."""
        church = render.slugify(self.options.church_name, max_length=40)
        target = render.slugify(self.name, max_length=40)
        return f"georg:{church}:phone-service:{service_date.isoformat()}:{target}"

    def _attach_phone_service(
        self, state: dict[str, Any], entry: dict[str, Any], now: str
    ) -> tuple[dict[str, Any], bool]:
        """Attach or replace the service slot without touching sermon metadata/audio."""
        updated = dict(state)
        existing_phone_audio = updated.get("phone_audio")
        phone_audio = dict(existing_phone_audio) if isinstance(existing_phone_audio, dict) else {}
        if phone_audio.get("service") == entry:
            return updated, False
        phone_audio["service"] = entry
        updated["phone_audio"] = phone_audio
        updated["updated_at"] = now
        updated["content_hash"] = hashlib.sha256(
            _json_bytes(
                {
                    key: value
                    for key, value in updated.items()
                    if key not in ("content_hash", "updated_at")
                }
            )
        ).hexdigest()
        self._write_state(str(updated["publication_key"]), updated)
        return updated, True

    def import_phone_service_files(
        self, files: Sequence[tuple[date, Path]]
    ) -> PhoneServiceImportResult:
        """Import legacy full-service MP3s content-addressed and rebuild once.

        A file whose date matches published sermon states attaches to every matching
        state. A date without a sermon becomes a service-only publication state that
        appears only in `phone/manifest.json`, never in web pages, search, catalog, or
        the podcast feed. Re-running with the same files changes no publication state.
        """
        ordered = sorted(files, key=lambda item: (item[0].isoformat(), str(item[1])))
        if len({service_date for service_date, _path in ordered}) != len(ordered):
            raise ModuleError(f"{self.name}: duplicate legacy phone-service date")

        states = self._scan_states()
        self._assert_first_write_ownership()
        now = self._clock().astimezone(UTC).isoformat()
        uploaded = 0
        attached = 0
        created = 0
        unchanged = 0

        for service_date, path in ordered:
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise ModuleError(f"{self.name}: cannot read {path}: {exc}") from exc
            if not data:
                raise ModuleError(f"{self.name}: {path} is empty")
            entry, file_uploaded = self._store_phone_audio(
                data, "audio/mpeg", self._duration_prober(data, ".mp3")
            )
            uploaded += file_uploaded
            service_date_text = service_date.isoformat()
            matching_indexes = [
                index
                for index, state in enumerate(states)
                if state.get("state") == "published"
                and state.get("service_date") == service_date_text
                and not state.get("phone_service_only")
            ]
            file_changed = False
            if matching_indexes:
                for index in matching_indexes:
                    updated, changed = self._attach_phone_service(states[index], entry, now)
                    if changed:
                        states[index] = updated
                        attached += 1
                        file_changed = True
            else:
                publication_key = self.phone_service_publication_key(service_date)
                existing_index = next(
                    (
                        index
                        for index, state in enumerate(states)
                        if state.get("publication_key") == publication_key
                    ),
                    None,
                )
                if existing_index is not None:
                    updated, changed = self._attach_phone_service(
                        states[existing_index], entry, now
                    )
                    if changed:
                        states[existing_index] = updated
                        attached += 1
                        file_changed = True
                else:
                    state: dict[str, Any] = {
                        "schema": STATE_SCHEMA_PHONE_SERVICE,
                        "state": "published",
                        "publication_key": publication_key,
                        "phone_service_only": True,
                        "service_date": service_date_text,
                        "metadata": render.normalized_metadata({}),
                        "phone_audio": {"service": entry},
                        "first_published_at": now,
                        "updated_at": now,
                    }
                    state["content_hash"] = hashlib.sha256(
                        _json_bytes(
                            {
                                key: value
                                for key, value in state.items()
                                if key not in ("content_hash", "updated_at")
                            }
                        )
                    ).hexdigest()
                    self._write_state(publication_key, state)
                    states.append(state)
                    created += 1
                    file_changed = True
            if not file_changed:
                unchanged += 1

        self._build_site(states, states_complete=True, verify_existing=False)
        return PhoneServiceImportResult(
            files=len(ordered),
            uploaded=uploaded,
            attached=attached,
            created=created,
            unchanged=unchanged,
        )

    # ----- external audio import (ADR 0007 §3) ------------------------------

    def validate_external_sermon(self, item: ExternalSermonImport) -> None:
        """Validate one external import without writing it (used by dry runs)."""
        audio_values = (item.url, item.size, item.mime)
        if all(value is None for value in audio_values):
            return
        if any(value is None for value in audio_values):
            raise ModuleError(
                f"{self.name}: external audio for {item.legacy_id!r} requires all of "
                "url, size, and mime, or none of them for a text-only sermon"
            )
        self._validate_external_audio(item)

    def _validate_external_audio(self, item: ExternalSermonImport) -> None:
        assert item.url is not None
        parts = urlsplit(item.url)
        if parts.scheme != "https" or not parts.netloc:
            raise ModuleError(
                f"{self.name}: external audio URL for {item.legacy_id!r} must be an "
                "absolute https:// URL"
            )
        managed_prefixes = (
            f"{self.options.base}/assets/",
            f"{self.options.base}/_meta/",
            f"{self.options.base}/sermons/",
        )
        if item.url.startswith(managed_prefixes):
            raise ModuleError(
                f"{self.name}: external audio URL for {item.legacy_id!r} points at "
                "Georg-managed archive content, not a legacy object"
            )
        if not isinstance(item.size, int) or item.size <= 0:
            raise ModuleError(
                f"{self.name}: external audio size for {item.legacy_id!r} must be a "
                "positive byte length"
            )
        if not item.mime:
            raise ModuleError(
                f"{self.name}: external audio for {item.legacy_id!r} requires a MIME type"
            )
        if item.duration_ms is not None and (
            not isinstance(item.duration_ms, int) or item.duration_ms < 0
        ):
            raise ModuleError(
                f"{self.name}: external audio duration_ms for {item.legacy_id!r} must "
                "be a non-negative integer or None"
            )

    def import_publication_key(self, legacy_id: str) -> str:
        """Namespaced publication key of one imported legacy sermon."""
        church = render.slugify(self.options.church_name, max_length=40)
        target = render.slugify(self.name, max_length=40)
        return f"georg:{church}:legacy-import:{legacy_id}:{target}"

    def _external_import_prior(
        self, item: ExternalSermonImport, publication_key: str, states: list[dict[str, Any]]
    ) -> tuple[str, dict[str, Any] | None]:
        """Exact prior state, or the unique already-imported state for the same audio URL."""
        prior = self._read_state(publication_key)
        generated_id = deterministic_legacy_id(item.service_date, item.title, item.url)
        if prior is not None or item.url is None or item.legacy_id != generated_id:
            return publication_key, prior
        url_digest = hashlib.sha256(item.url.encode()).hexdigest()[:10]
        matches = []
        for state in states:
            audio = state.get("audio") or {}
            legacy_id = str(state.get("legacy_id") or "")
            if (
                state.get("schema") == STATE_SCHEMA_EXTERNAL
                and audio.get("external")
                and audio.get("url") == item.url
                and legacy_id.endswith(f"-{url_digest}")
            ):
                matches.append(state)
        unique_matches = {str(match.get("publication_key") or ""): match for match in matches}
        if len(unique_matches) != 1:
            return publication_key, None
        matched = next(iter(unique_matches.values()))
        return str(matched["publication_key"]), matched

    def _external_import_location(
        self,
        item: ExternalSermonImport,
        publication_key: str,
        prior: dict[str, Any] | None,
        states: list[dict[str, Any]],
        planned: list[dict[str, Any]],
    ) -> tuple[str, str]:
        if prior is not None and prior.get("slug"):
            return str(prior["slug"]), str(prior["canonical_path"])
        taken = {
            state.get("slug")
            for state in (*states, *planned)
            if state.get("publication_key") != publication_key
        }
        normalized = render.normalized_metadata(
            {"title": item.title, "occasion": item.occasion, "series": item.series}
        )
        title_basis = (
            normalized.get("title")
            or normalized.get("occasion")
            or normalized.get("series")
            or "sermon"
        )
        base = f"{item.service_date.isoformat()}-{render.slugify(str(title_basis), 40)}"
        slug = base
        if slug in taken:
            slug = f"{base}-{render.short_hash(publication_key, 6)}"
        return slug, f"sermons/{item.service_date.isoformat()[:4]}/{slug}/"

    def preview_external_import_targets(self, items: list[ExternalSermonImport]) -> dict[str, str]:
        """Exact would-be public URLs of an import batch, without writing anything."""
        for item in items:
            self.validate_external_sermon(item)
        refusal = self._ownership_refusal_message()
        if refusal is not None:
            raise ModuleError(f"{self.name}: {refusal}")
        states = self._scan_states()
        planned: list[dict[str, Any]] = []
        targets: dict[str, str] = {}
        for item in sorted(items, key=lambda i: (i.service_date.isoformat(), i.legacy_id)):
            input_publication_key = self.import_publication_key(item.legacy_id)
            publication_key, prior = self._external_import_prior(
                item, input_publication_key, [*states, *planned]
            )
            slug, canonical_path = self._external_import_location(
                item, publication_key, prior, states, planned
            )
            planned.append(
                {
                    "schema": STATE_SCHEMA_EXTERNAL,
                    "publication_key": publication_key,
                    "legacy_id": item.legacy_id,
                    "slug": slug,
                    "canonical_path": canonical_path,
                    "audio": {"external": True, "url": item.url} if item.url else None,
                }
            )
            targets[input_publication_key] = render.sermon_url(self.options, canonical_path)
        return targets

    def import_external_sermons(self, items: list[ExternalSermonImport]) -> list[ExternalRef]:
        """Publish schema-v2 external-audio states for legacy sermons, then rebuild once.

        Idempotent: re-importing the same legacy id updates metadata in place, keeping
        slug, canonical path, and first-published timestamp, never duplicating sermons.
        No audio bytes are uploaded, copied, read, or deleted at any point.
        """
        for item in items:
            self.validate_external_sermon(item)
        now = self._clock().astimezone(UTC).isoformat()
        states = self._scan_states()
        self._assert_first_write_ownership()
        refs: list[ExternalRef] = []
        written: list[dict[str, Any]] = []
        for item in sorted(items, key=lambda i: (i.service_date.isoformat(), i.legacy_id)):
            publication_key = self.import_publication_key(item.legacy_id)
            publication_key, prior = self._external_import_prior(item, publication_key, states)
            slug, canonical_path = self._external_import_location(
                item, publication_key, prior, states, written
            )
            audio: dict[str, Any] | None = None
            if item.url is not None:
                audio = {
                    "external": True,
                    "url": item.url,
                    "size": item.size,
                    "mime": item.mime,
                    "duration_ms": item.duration_ms,
                }
                if item.key:
                    audio["key"] = item.key
            first_published_at = (prior or {}).get("first_published_at")
            if not first_published_at:
                first_published_at = (
                    item.published_at.astimezone(UTC).isoformat()
                    if item.published_at is not None
                    else now
                )
            state = {
                "schema": STATE_SCHEMA_EXTERNAL,
                "state": "published",
                "publication_key": publication_key,
                "legacy_id": str((prior or {}).get("legacy_id") or item.legacy_id),
                "slug": slug,
                "canonical_path": canonical_path,
                "service_date": item.service_date.isoformat(),
                "metadata": render.normalized_metadata(
                    {
                        "title": item.title,
                        "preacher": item.preacher,
                        "series": item.series,
                        "occasion": item.occasion
                        if item.occasion is not None
                        else ((prior or {}).get("metadata") or {}).get("occasion"),
                        "scripture": list(item.scripture),
                        "topics": list(item.topics),
                    }
                ),
                "summary": item.summary,
                "transcript_markdown": item.transcript_markdown
                if item.transcript_markdown is not None
                else (prior or {}).get("transcript_markdown"),
                "audio": audio,
                "feed_guid": item.feed_guid
                if item.feed_guid is not None
                else (prior or {}).get("feed_guid"),
                "first_published_at": first_published_at,
                "updated_at": now,
            }
            prior_phone_audio = (prior or {}).get("phone_audio")
            if (
                str((prior or {}).get("service_date") or "") == item.service_date.isoformat()
                and isinstance(prior_phone_audio, dict)
                and prior_phone_audio
            ):
                state["phone_audio"] = dict(prior_phone_audio)
            state["content_hash"] = hashlib.sha256(
                _json_bytes(
                    {k: v for k, v in state.items() if k not in ("content_hash", "updated_at")}
                )
            ).hexdigest()
            self._write_state(publication_key, state)
            states = [s for s in states if s.get("publication_key") != publication_key]
            states.append(state)
            written.append(state)
            refs.append(
                ExternalRef(
                    target=self.name,
                    external_id=self._state_key(publication_key),
                    url=render.sermon_url(self.options, canonical_path),
                    written_at=self._clock().astimezone(UTC),
                )
            )
        if written:
            self._build_site(states, states_complete=True, verify_existing=False)
        return refs

    # ----- legacy import browsing (ADR 0007 §3.3) --------------------------

    def _is_legacy_key(self, key: str) -> bool:
        """Whether `key` is outside Georg's managed write boundary and listable."""
        if self.options.prefix and key.startswith(self.options.prefix):
            return False
        return bool(self.options.prefix) or not is_managed_archive_key(key)

    def list_legacy_audio(
        self, legacy_prefix: str, *, offset: int = 0, limit: int = 50
    ) -> tuple[list[LegacyAudioObject], int]:
        """One page of audio objects under a legacy prefix, plus the total count.

        Read-only LIST/HEAD of individual objects outside the managed write
        boundary — never a write. Keys inside the configured prefix (or inside
        the managed keyspace for a prefixless archive) are excluded even when
        the legacy prefix overlaps them.
        """
        cleaned = legacy_prefix.strip().strip("/")
        if not cleaned:
            raise ModuleError(f"{self.name}: a legacy key prefix is required")
        if any(segment in ("", ".", "..") for segment in cleaned.split("/")):
            raise ModuleError(f"{self.name}: malformed legacy key prefix {legacy_prefix!r}")
        keys = sorted(
            key
            for key in self._store.list_keys(cleaned)
            if not key.endswith("/") and is_audio_key(key) and self._is_legacy_key(key)
        )
        total = len(keys)
        page: list[LegacyAudioObject] = []
        for key in keys[offset : offset + limit]:
            head = self._store.head(key)
            page.append(LegacyAudioObject(key=key, size=head.size if head else None))
        return page, total

    def imported_legacy_sermons(self) -> list[dict[str, Any]]:
        """Published schema-v2 external-audio states, shaped for re-import editing."""
        rows: list[dict[str, Any]] = []
        for state in self._scan_states():
            audio = state.get("audio") or {}
            if (
                state.get("schema") != STATE_SCHEMA_EXTERNAL
                or state.get("state") != "published"
                or not audio.get("external")
            ):
                continue
            publication_key = str(state.get("publication_key") or "")
            legacy_id = state.get("legacy_id")
            if not isinstance(legacy_id, str) or not legacy_id:
                # States written before legacy_id was persisted: parse around the
                # fixed marker so a church or output rename cannot corrupt the id.
                marker = ":legacy-import:"
                if marker in publication_key:
                    remainder = publication_key.split(marker, 1)[1]
                    legacy_id = remainder.rsplit(":", 1)[0] if ":" in remainder else remainder
                else:
                    legacy_id = publication_key
            meta = state.get("metadata") or {}
            rows.append(
                {
                    "legacy_id": legacy_id,
                    "key": audio.get("key"),
                    "url": audio.get("url"),
                    "size": audio.get("size"),
                    "mime": audio.get("mime"),
                    "duration_ms": audio.get("duration_ms"),
                    "service_date": state.get("service_date"),
                    "title": meta.get("title"),
                    "preacher": meta.get("preacher"),
                    "series": meta.get("series"),
                    "occasion": meta.get("occasion"),
                    "topics": list(meta.get("topics") or ()),
                    "scripture": "; ".join(meta.get("scripture") or ()) or None,
                    "summary": state.get("summary"),
                    "page_url": render.sermon_url(self.options, str(state.get("canonical_path")))
                    if state.get("canonical_path")
                    else None,
                }
            )
        rows.sort(key=lambda row: (str(row.get("service_date") or ""), str(row["legacy_id"])))
        return rows

    # ----- site generation -------------------------------------------------

    def _branding(self) -> tuple[render.Branding, dict[str, Generated]]:
        """Immutable branding/theme/search-js objects and the keys pages reference."""
        assets: dict[str, Generated] = {}

        font_keys: dict[str, str] = {}
        for kind, data in (
            ("body", self.options.body_woff2_bytes()),
            ("heading", self.options.heading_woff2_bytes()),
        ):
            if not data:
                continue
            digest = hashlib.sha256(data).hexdigest()[:16]
            rel = f"assets/branding/font-{digest}.woff2"
            assets[rel] = Generated(data, CONTENT_TYPES[".woff2"], immutable=True)
            font_keys[kind] = rel

        logo_bytes = self.options.logo_bytes()
        logo_on_dark = bool(logo_bytes and is_light_transparent_png(logo_bytes))
        body_font_url = None
        if "body" in font_keys:
            body_font_url = "../branding/" + font_keys["body"].rsplit("/", 1)[-1]
        heading_font_url = None
        if "heading" in font_keys:
            heading_font_url = "../branding/" + font_keys["heading"].rsplit("/", 1)[-1]
        css = theme_css(
            self.options,
            logo_on_dark=logo_on_dark,
            body_woff2_url=body_font_url,
            heading_woff2_url=heading_font_url,
        ).encode()
        css_rel = f"assets/theme/theme-{hashlib.sha256(css).hexdigest()[:16]}.css"
        assets[css_rel] = Generated(css, CONTENT_TYPES[".css"], immutable=True)

        js = search.search_js()
        js_rel = f"assets/search/search-{hashlib.sha256(js).hexdigest()[:16]}.js"
        assets[js_rel] = Generated(js, CONTENT_TYPES[".js"], immutable=True)

        logo_rel = None
        logo_mime = "image/png"
        if logo_bytes:
            logo_mime = "image/webp" if logo_bytes[:4] == b"RIFF" else "image/png"
            ext = "webp" if logo_mime == "image/webp" else "png"
            logo_rel = f"assets/branding/logo-{hashlib.sha256(logo_bytes).hexdigest()[:16]}.{ext}"
            assets[logo_rel] = Generated(logo_bytes, logo_mime, immutable=True)

        def icon_mime(data: bytes) -> str:
            return "image/x-icon" if data[:4] == b"\x00\x00\x01\x00" else "image/png"

        favicon_rel = None
        favicon_mime = "image/png"
        favicon_bytes = self.options.favicon_bytes()
        if favicon_bytes:
            favicon_mime = icon_mime(favicon_bytes)
            ext = "ico" if favicon_mime == "image/x-icon" else "png"
            favicon_rel = (
                f"assets/branding/favicon-{hashlib.sha256(favicon_bytes).hexdigest()[:16]}.{ext}"
            )
            assets[favicon_rel] = Generated(favicon_bytes, favicon_mime, immutable=True)
        elif logo_bytes and logo_mime == "image/png" and logo_rel:
            favicon_rel, favicon_mime = logo_rel, logo_mime

        apple_touch_rel = None
        apple_touch_mime = "image/png"
        apple_bytes = self.options.apple_touch_icon_bytes()
        if apple_bytes:
            apple_touch_mime = icon_mime(apple_bytes)
            if favicon_bytes == apple_bytes and favicon_rel:
                apple_touch_rel = favicon_rel
            else:
                ext = "ico" if apple_touch_mime == "image/x-icon" else "png"
                apple_touch_rel = (
                    "assets/branding/apple-touch-icon-"
                    f"{hashlib.sha256(apple_bytes).hexdigest()[:16]}.{ext}"
                )
                assets[apple_touch_rel] = Generated(apple_bytes, apple_touch_mime, immutable=True)
        elif favicon_rel:
            apple_touch_rel, apple_touch_mime = favicon_rel, favicon_mime

        activity_key = None
        if self.options.analytics_provider is not None:
            assets[embed.ACTIVITY_JS_KEY] = Generated(
                embed.activity_js(self.options),
                CONTENT_TYPES[".js"],
                immutable=False,
            )
            activity_key = embed.ACTIVITY_JS_KEY

        branding = render.Branding(
            theme_css_key=css_rel,
            search_js_key=js_rel,
            activity_js_key=activity_key,
            logo_key=logo_rel,
            logo_mime=logo_mime,
            favicon_key=favicon_rel,
            favicon_mime=favicon_mime,
            apple_touch_icon_key=apple_touch_rel,
            apple_touch_icon_mime=apple_touch_mime,
        )
        return branding, assets

    def _generation(self, states: list[dict[str, Any]]) -> dict[str, Generated]:
        """The complete proposed object set, prefix-relative, minus audio."""
        base_branding, objects = self._branding()
        all_published = [render.normalize_state(s) for s in states if s.get("state") == "published"]
        published = [s for s in all_published if not s.get("phone_service_only")]
        withdrawn = [s for s in states if s.get("state") == "withdrawn"]
        browse = render.build_browse_data(published, self.options)
        branding = replace(base_branding, show_topics=browse.context.show_topics)

        for state in sorted(published, key=lambda s: s.get("slug") or ""):
            path = state["canonical_path"] + "index.html"
            objects[path] = Generated(
                render.sermon_page(self.options, branding, state, browse.context),
                CONTENT_TYPES[".html"],
                immutable=False,
            )
        for state in sorted(withdrawn, key=lambda s: s.get("slug") or ""):
            path = state["canonical_path"] + "index.html"
            objects[path] = Generated(
                render.tombstone_page(self.options, branding, state),
                CONTENT_TYPES[".html"],
                immutable=False,
            )

        objects["index.html"] = Generated(
            render.home_page(self.options, branding, published, browse.context),
            CONTENT_TYPES[".html"],
            immutable=False,
        )

        axes = (
            ("preachers", browse.preachers, "Preachers"),
            ("occasions", browse.occasions, "Occasions"),
            ("years", browse.years, "Years"),
            ("topics", browse.topics, "Topics"),
        )
        for kind, axis, heading in axes:
            objects[f"{kind}/index.html"] = Generated(
                render.browse_index_page(
                    self.options,
                    branding,
                    kind=kind,
                    groups=axis.groups,
                    labels=axis.labels,
                    depth=1,
                    heading=heading,
                    ordered_keys=axis.ordered_keys,
                ),
                CONTENT_TYPES[".html"],
                immutable=False,
            )
            for key in sorted(axis.groups):
                objects[f"{kind}/{key}/index.html"] = Generated(
                    render.browse_group_page(
                        self.options,
                        branding,
                        title=axis.labels[key],
                        states=axis.groups[key],
                        context=browse.context,
                    ),
                    CONTENT_TYPES[".html"],
                    immutable=False,
                )

        for source_key, target_key in sorted(browse.occasion_redirects.items()):
            objects[f"occasions/{source_key}/index.html"] = Generated(
                render.redirect_page(
                    self.options,
                    branding,
                    title=browse.occasions.labels[target_key],
                    target_href=f"../{target_key}/",
                    depth=2,
                ),
                CONTENT_TYPES[".html"],
                immutable=False,
            )

        # Search: immutable chunks + mutable manifest and page.
        chunks, vocabulary = search.build_chunks(published)
        for raw, digest in sorted(v for v in chunks.values()):
            objects[f"assets/search/{digest}.json"] = Generated(
                raw, CONTENT_TYPES[".json"], immutable=True
            )
        objects["search/index.json"] = Generated(
            search.manifest_json(chunks, vocabulary, len(published)),
            CONTENT_TYPES[".json"],
            immutable=False,
        )
        objects["search/index.html"] = Generated(
            render.search_page(self.options, branding),
            CONTENT_TYPES[".html"],
            immutable=False,
        )

        objects["catalog.json"] = Generated(
            render.catalog_json(self.options, published, browse.context),
            CONTENT_TYPES[".json"],
            immutable=False,
        )
        objects["latest.json"] = Generated(
            render.latest_json(self.options, published),
            "application/json; charset=utf-8",
            immutable=False,
        )
        objects[embed.LATEST_JS_KEY] = Generated(
            embed.latest_widget_js(
                self.options, tracking=self.options.analytics_provider is not None
            ),
            CONTENT_TYPES[".js"],
            immutable=False,
        )
        objects[embed.LATEST_HTML_KEY] = Generated(
            embed.latest_embed_html(
                self.options, theme_css_href=f"../{base_branding.theme_css_key}"
            ),
            CONTENT_TYPES[".html"],
            immutable=False,
        )
        objects["feed.xml"] = Generated(
            render.feed_xml(self.options, published),
            CONTENT_TYPES[".xml"],
            immutable=False,
            mutable_cache=FEED_CACHE,
        )
        if self.options.phone_sermon_rendition or self.options.phone_service_rendition:
            objects["phone/manifest.json"] = Generated(
                render.phone_manifest_json(self.options, all_published),
                "application/json; charset=utf-8",
                immutable=False,
            )
        urls = [self.options.base + "/"]
        for state in published:
            urls.append(render.sermon_url(self.options, state["canonical_path"]))
        objects["sitemap.xml"] = Generated(
            render.sitemap_xml(self.options, urls),
            CONTENT_TYPES[".xml"],
            immutable=False,
        )
        objects["robots.txt"] = Generated(
            render.robots_txt(), CONTENT_TYPES[".txt"], immutable=False
        )
        return objects

    def _parse_build_manifest(self, raw: bytes | None) -> dict[str, Any] | None:
        if raw is None:
            return None
        try:
            manifest = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(manifest, dict):
            return {}
        objects = manifest.get("objects")
        if manifest.get("schema") != BUILD_SCHEMA or not isinstance(objects, dict):
            return {}
        generator = manifest.get("generator")
        if generator is not None and generator != GENERATOR_MARKER:
            return {}
        if generator is None and (not objects or not isinstance(manifest.get("built_at"), str)):
            return {}  # markerless manifests are accepted only for legacy completed builds
        return manifest

    def _read_build_manifest(self) -> dict[str, Any]:
        return self._parse_build_manifest(self._store.get(self._key("_meta/build.json"))) or {}

    def _ownership_conflicts(self) -> tuple[list[str], list[str], bool]:
        """Foreign boundary objects when no valid build manifest proves Georg ownership."""
        build_key = self._key("_meta/build.json")
        raw_build = self._store.get(build_key)
        if self._parse_build_manifest(raw_build):
            return [], [], True

        collisions: list[str] = []
        if raw_build is not None:
            collisions.append("_meta/build.json")
        for rel in BOUNDARY_ROOT_OBJECTS:
            if self._store.head(self._key(rel)) is not None:
                collisions.append(rel)

        foreign: list[str] = []
        if not collisions:
            # Before ownership is established the managed namespace must be empty:
            # with an empty prefix that means a dedicated empty bucket, and with a
            # non-empty prefix it means no pre-existing objects below that prefix.
            # One content key is enough to prove the namespace is occupied. A key
            # exactly equal to the prefix is only an S3 console folder marker: Georg
            # can never write it (its prefix-relative key is empty), so it collides
            # with nothing.
            # Ownership is established once per archive; use the paginated listing so
            # a short or implementation-specific page can never hide foreign content.
            foreign = [
                key
                for key in self._store.list_keys(self.options.prefix)
                if key != self.options.prefix
            ]
        return sorted(set(collisions)), sorted(set(foreign)), False

    def _ownership_refusal_message(self) -> str | None:
        collisions, foreign, owned = self._ownership_conflicts()
        if owned or not (collisions or foreign):
            return None
        if collisions:
            detail = "existing file(s) at " + ", ".join(collisions)
        else:
            examples = ", ".join(foreign[:3])
            extra = f" and {len(foreign) - 3} more" if len(foreign) > 3 else ""
            detail = f"existing object(s) Georg did not create ({examples}{extra})"
        if self.options.prefix:
            remedy = "Choose a different empty prefix or use a dedicated empty bucket."
        else:
            remedy = (
                "Configure a non-empty prefix such as 'georg/' or use a dedicated empty bucket."
            )
        return (
            f"found {detail}, but no Georg build manifest proves this archive owns them. "
            "Georg will not overwrite or delete files it did not create. "
            f"{remedy}"
        )

    def _manifest_payload(
        self,
        objects: dict[str, str],
        *,
        invalidation_id: str | None,
        complete: bool,
    ) -> dict[str, Any]:
        return {
            "schema": BUILD_SCHEMA,
            "generator": GENERATOR_MARKER,
            "built_at": self._clock().astimezone(UTC).isoformat(),
            "objects": objects,
            "invalidation": invalidation_id,
            "complete": complete,
        }

    def _write_build_manifest(
        self,
        objects: dict[str, str],
        *,
        invalidation_id: str | None,
        complete: bool,
    ) -> None:
        self._store.put(
            self._key("_meta/build.json"),
            _json_bytes(
                self._manifest_payload(objects, invalidation_id=invalidation_id, complete=complete)
            ),
            content_type="application/json",
            cache_control=META_CACHE,
        )

    def _assert_first_write_ownership(self) -> None:
        refusal = self._ownership_refusal_message()
        if refusal is not None:
            raise ModuleError(f"{self.name}: {refusal}")
        if not self._read_build_manifest():
            # Ownership is established before any other write. If the process crashes
            # mid-publish, this lineage object lets the retry proceed while foreign
            # objects still trigger the refusal above on a genuinely first publish.
            self._write_build_manifest({}, invalidation_id=None, complete=False)

    @staticmethod
    def _viewer_paths(rel_key: str, prefix: str) -> list[str]:
        """Both cache forms of a mutable object: directory URL and explicit index."""
        if rel_key.endswith("/index.html"):
            directory = "/" + rel_key[: -len("index.html")]
            return [directory, "/" + rel_key]
        if rel_key == "index.html":
            return ["/", "/index.html"]
        return ["/" + rel_key]

    def _build_site(
        self,
        states: list[dict[str, Any]],
        *,
        states_complete: bool = False,
        verify_existing: bool = True,
    ) -> None:
        """Converge the bucket on the proposed generation; the completed build manifest
        is written last, so a crash mid-build simply retries against the ownership stub."""
        if states_complete:
            current_by_key = {str(state.get("publication_key")): state for state in states}
        else:
            current_by_key = {
                str(state.get("publication_key")): state for state in self._scan_states()
            }
            for state in states:
                current_by_key[str(state.get("publication_key"))] = state
        proposed = self._generation(list(current_by_key.values()))
        prior_manifest = self._read_build_manifest()
        prior_objects: dict[str, str] = prior_manifest.get("objects") or {}

        changed: list[str] = []

        # Dependency order: immutable assets before the HTML that references them,
        # then sermon pages, browse pages, and finally shared discovery files.
        def order(rel: str) -> int:
            if rel.startswith("assets/"):
                return 0
            if rel.startswith("sermons/"):
                return 1
            if rel.startswith(
                ("preachers/", "series/", "occasions/", "years/", "scripture/", "topics/")
            ):
                return 2
            return 3

        complete_prior = prior_manifest.get("complete") is True
        if complete_prior:
            prior_invalidation = prior_manifest.get("invalidation")
            self._write_build_manifest(
                prior_objects,
                invalidation_id=prior_invalidation if isinstance(prior_invalidation, str) else None,
                complete=False,
            )
        verify_objects = verify_existing or not complete_prior
        for rel in sorted(proposed, key=lambda r: (order(r), r)):
            obj = proposed[rel]
            if not verify_objects and prior_objects.get(rel) == obj.sha256:
                continue  # completed manifest proves this exact object was written
            if obj.immutable:
                head = self._store.head(self._key(rel))
                if head is not None and head.size == len(obj.data) and head.sha256 == obj.sha256:
                    continue  # verified content hash matches the content-addressed object
            elif prior_objects.get(rel) == obj.sha256:
                head = self._store.head(self._key(rel))
                if head is not None and head.size == len(obj.data) and head.sha256 == obj.sha256:
                    continue  # unchanged mutable object already written (verified by content hash)
            self._store.put(
                self._key(rel),
                obj.data,
                content_type=obj.content_type,
                cache_control=obj.cache_control,
            )
            if not obj.immutable:
                changed.append(rel)

        # Mutable objects removed from the generation (e.g. an emptied year page).
        for rel in sorted(set(prior_objects) - set(proposed)):
            if rel.startswith(("assets/", "_meta/", "share/")):
                # immutable/meta/private objects are never garbage-collected here
                continue
            self._store.delete(self._key(rel))
            changed.append(rel)

        distribution = self.options.cloudfront_distribution_id
        invalidation_id = None
        if distribution and self._invalidator and changed:
            paths: list[str] = []
            for rel in sorted(set(changed)):
                paths.extend(self._viewer_paths(rel, self.options.prefix))
            for start in range(0, len(paths), INVALIDATION_BATCH_SIZE):
                batch = paths[start : start + INVALIDATION_BATCH_SIZE]
                invalidation_id = self._invalidator.create_invalidation(distribution, batch)

        objects = {rel: obj.sha256 for rel, obj in sorted(proposed.items())}
        self._write_build_manifest(objects, invalidation_id=invalidation_id, complete=True)

    # ----- additive capabilities --------------------------------------------

    def check(self) -> CheckResult:
        """Connection check for `/admin/inputs-outputs`.

        The write probe is one temporary object under the configured prefix's `_meta/`
        directory and is deleted before returning. Public-serving probes are warn-only;
        object-store failures are fatal. Messages never contain credentials.
        """
        # The display name is the raw configured value: an `env:NAME` reference reveals
        # nothing, while the resolved value could itself be sensitive.
        bucket = self.options.bucket
        where = f"bucket {bucket!r}" + (
            f" prefix {self.options.prefix!r}" if self.options.prefix else ""
        )

        def redacted(exc: Exception) -> str:
            detail = str(exc)
            for secret in (self.options.access_key_id, self.options.secret_access_key):
                if secret and len(secret) >= 8 and secret in detail:
                    detail = detail.replace(secret, "***")
            return detail

        try:
            self._store.list_keys(self.options.prefix, max_keys=1)
            build = self._store.head(self._key("_meta/build.json"))
            state_keys = self._store.list_keys(self._key("_meta/publications/"))
            ownership_refusal = self._ownership_refusal_message()
        except Exception as exc:
            return CheckResult(False, f"Cannot read the archive {where}: {redacted(exc)}")

        warnings: list[str] = []
        if ownership_refusal is not None:
            collision_warning = (
                f"collision warning: first publish or rebuild will refuse: {ownership_refusal}"
            )
            warnings.append(collision_warning)

        probe_rel = f"_meta/connection-probe-{uuid.uuid4().hex}.txt"
        probe_key = self._key(probe_rel)
        probe_data = b"georg static archive connection probe\n"
        write_error: str | None = None
        probe_readable = False
        try:
            self._store.put(
                probe_key,
                probe_data,
                content_type="text/plain; charset=utf-8",
                cache_control=META_CACHE,
            )
            head = self._store.head(probe_key)
            if head is None:
                write_error = "write probe was not visible after PUT"
            elif head.size != len(probe_data):
                write_error = "write probe size did not match after PUT"
            else:
                probe_readable = True
        except Exception as exc:
            write_error = redacted(exc)

        public_probe_rel = f"connection-probe-{uuid.uuid4().hex}/index.html"
        public_probe_key = self._key(public_probe_rel)
        public_probe_data = b"<!doctype html><title>connection probe</title>\n"
        public_probe_ready = False
        public_probe_written = False
        if probe_readable:
            try:
                self._store.put(
                    public_probe_key,
                    public_probe_data,
                    content_type="text/html; charset=utf-8",
                    cache_control=MUTABLE_CACHE,
                )
                public_probe_written = True
                public_probe_ready = self._store.head(public_probe_key) is not None
                if not public_probe_ready:
                    warnings.append("public serving probe was not visible after PUT")
            except Exception as exc:
                warnings.append(f"public serving probe setup failed: {redacted(exc)}")

        public_notes: list[str] = []
        probe_url = f"{self.options.base}/{public_probe_rel[: -len('index.html')]}"
        if public_probe_ready and self._http_get is not None:
            try:
                status, headers, body = self._http_get(probe_url, {}, 5.0)
                normalized_headers = {k.lower(): v for k, v in headers.items()}
                if status != 200:
                    warnings.append(
                        "public serving check returned HTTP "
                        f"{status} for a directory-style URL; configure index.html rewrites"
                    )
                elif public_probe_data not in body:
                    warnings.append(
                        "public serving check did not return the uploaded probe object; "
                        "configure index.html rewrites or disable fallback HTML"
                    )
                elif "text/html" not in normalized_headers.get("content-type", ""):
                    warnings.append(
                        "public serving check returned an unexpected content type "
                        "for the probe object"
                    )
                else:
                    public_notes.append("GET 200")
            except Exception as exc:
                warnings.append(f"public serving probe is not reachable yet: {redacted(exc)}")
            try:
                range_status, _headers, _body = self._http_get(
                    probe_url, {"Range": "bytes=0-0"}, 5.0
                )
                if range_status == 206:
                    public_notes.append("Range 206")
                else:
                    warnings.append(
                        "Range probe returned HTTP "
                        f"{range_status}, not 206 Partial Content; audio seeking may be degraded"
                    )
            except Exception as exc:
                warnings.append(f"Range probe could not run: {redacted(exc)}")

        if probe_readable and self._http_get is not None:
            meta_probe_url = f"{self.options.base}/{probe_rel}"
            try:
                meta_status, _headers, meta_body = self._http_get(meta_probe_url, {}, 5.0)
                if meta_status == 200 and probe_data in meta_body:
                    warnings.append(
                        "internal _meta probe is publicly readable; configure the serving "
                        "layer to deny _meta/ to anonymous visitors"
                    )
            except Exception:
                pass

        delete_error: str | None = None
        cleanup_keys = [probe_key]
        if public_probe_written:
            cleanup_keys.append(public_probe_key)
        for cleanup_key in cleanup_keys:
            try:
                self._store.delete(cleanup_key)
            except Exception as exc:
                detail = redacted(exc)
                delete_error = detail if delete_error is None else f"{delete_error}; {detail}"

        if write_error or delete_error:
            parts = []
            if write_error:
                parts.append(f"write probe failed: {write_error}")
            if delete_error:
                parts.append(f"probe cleanup/delete failed: {delete_error}")
            detail = "; ".join(parts)
            return CheckResult(False, f"Cannot write inside the archive {where}: {detail}")

        count = len([k for k in state_keys if k.endswith(".json")])
        state = "no build yet" if build is None else "a completed build"
        details = [state, f"{count} publication state(s)", "write probe passed"]
        if public_notes:
            details.append("public serving " + " and ".join(public_notes))
        message = f"Connected to the archive {where}: " + ", ".join(details) + "."
        if warnings:
            message += " Warnings: " + "; ".join(warnings) + "."
        return CheckResult(True, message)

    def _probe_key_for_audio(self, audio: dict[str, Any]) -> str | None:
        """Bucket object key to probe for duration, or None when not in this archive."""
        if not audio.get("external"):
            key = audio.get("key")
            return key if isinstance(key, str) and key else None
        url = audio.get("url")
        key = audio.get("key")
        if isinstance(url, str) and url:
            base_prefix = f"{self.options.base}/"
            if url.startswith(base_prefix):
                rel = unquote(urlsplit(url[len(base_prefix) :]).path).lstrip("/")
                return self._key(rel) if rel else None
            if isinstance(key, str) and key:
                url_path = unquote(urlsplit(url).path).lstrip("/")
                if url_path == key.lstrip("/"):
                    return key
            return None
        return key if isinstance(key, str) and key else None

    def _reconcile_phone_pcm(self, states: list[dict[str, Any]]) -> None:
        """Reconcile state media metadata with the current media-generation options.

        Source MP3 bytes are read back from the archive's immutable phone chunks and
        verified against their state hashes, so this works after local retention cleanup.
        """
        now = self._clock().astimezone(UTC).isoformat()
        current_generation = pcm_generation_fingerprint(self.options)
        for index, state in enumerate(states):
            if state.get("state") != "published":
                continue
            publication_key = state.get("publication_key")
            if not isinstance(publication_key, str) or not publication_key:
                raise ModuleError(f"{self.name}: published state lacks a publication key")
            existing_audio = state.get("phone_audio")
            existing_audio = dict(existing_audio) if isinstance(existing_audio, dict) else {}
            changed = False
            phone_audio: dict[str, Any] = {}
            try:
                for slot, entry in existing_audio.items():
                    if isinstance(entry, dict):
                        normalized = self._with_phone_pcm(entry)
                        changed = changed or normalized != entry
                        phone_audio[slot] = normalized
                    else:
                        phone_audio[slot] = entry
            except ModuleError as exc:
                log.warning(
                    "%s: skipping PCM reconciliation for %s: %s",
                    self.name,
                    publication_key,
                    exc,
                )
                continue
            stored_generation = state.get("pcm_generation_hash")
            generation_changed = (
                stored_generation is not None and stored_generation != current_generation
            )
            if not changed and not generation_changed:
                continue
            fresh = self._read_state(publication_key)
            if fresh is None or fresh.get("state") != "published":
                continue
            fresh = render.normalize_state(fresh)
            fresh_audio = fresh.get("phone_audio")
            fresh_audio = dict(fresh_audio) if isinstance(fresh_audio, dict) else {}
            if fresh_audio != existing_audio:
                log.info(
                    "%s: skipping PCM state write for %s; state changed during rebuild",
                    self.name,
                    publication_key,
                )
                states[index] = fresh
                continue
            updated = dict(fresh)
            if phone_audio:
                updated["phone_audio"] = phone_audio
            updated["updated_at"] = now
            updated["pcm_generation_hash"] = current_generation
            updated["content_hash"] = hashlib.sha256(
                _json_bytes(
                    {
                        key: value
                        for key, value in updated.items()
                        if key not in ("content_hash", "updated_at")
                    }
                )
            ).hexdigest()
            self._write_state(publication_key, updated)
            states[index] = updated

    def _fill_missing_durations(self, states: list[dict[str, Any]]) -> None:
        """Probe and persist duration_ms for published audio states that lack it."""
        missing_by_key: dict[str, list[dict[str, Any]]] = {}
        for state in states:
            if state.get("state") != "published":
                continue
            audio = state.get("audio")
            if not isinstance(audio, dict):
                continue
            duration_ms = audio.get("duration_ms")
            if isinstance(duration_ms, int) and duration_ms > 0:
                continue
            key = self._probe_key_for_audio(audio)
            if key:
                missing_by_key.setdefault(key, []).append(state)
        if not missing_by_key:
            return

        def _probe_key(key: str) -> tuple[str, int | None]:
            try:
                data = self._store.get(key)
            except Exception as exc:
                log.warning("%s: could not fetch %r to probe duration: %s", self.name, key, exc)
                return key, None
            if not data:
                return key, None
            suffix = Path(key).suffix or ".mp3"
            return key, self._duration_prober(data, suffix)

        keys = list(missing_by_key)
        results: list[tuple[str, int | None]]
        if len(keys) == 1:
            results = [_probe_key(keys[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(8, len(keys))) as pool:
                results = list(pool.map(_probe_key, keys))

        updated = 0
        for key, duration_ms in results:
            if not (isinstance(duration_ms, int) and duration_ms > 0):
                continue
            for state in missing_by_key[key]:
                pub_key = state.get("publication_key")
                audio = state.get("audio")
                if not isinstance(pub_key, str) or not pub_key or not isinstance(audio, dict):
                    continue
                fresh = self._read_state(pub_key)
                if fresh is None or fresh.get("state") != "published":
                    continue
                fresh_audio = fresh.get("audio")
                if not isinstance(fresh_audio, dict):
                    continue
                if self._probe_key_for_audio(fresh_audio) != key:
                    continue
                fresh_duration = fresh_audio.get("duration_ms")
                if isinstance(fresh_duration, int) and fresh_duration > 0:
                    audio["duration_ms"] = fresh_duration
                    continue
                fresh_audio["duration_ms"] = duration_ms
                self._write_state(pub_key, fresh)
                audio["duration_ms"] = duration_ms
                updated += 1
        if updated:
            log.info("%s: backfilled audio duration for %d state(s)", self.name, updated)

    def rebuild(self) -> None:
        """Regenerate HTML/CSS/assets/catalog/search/feed from S3 state alone.

        Audio is never re-uploaded: immutable keys already present are skipped, and
        no local files are read, so rebuild works after retention cleanup. Missing PCM
        representations are transcoded from the archive's immutable phone chunks when
        `phone_stream_pcm` is enabled. Any published audio state missing `duration_ms`
        is probed once and persisted.
        """
        states = self._scan_states()
        self._assert_first_write_ownership()
        self._reconcile_phone_pcm(states)
        self._fill_missing_durations(states)
        self._build_site(states, verify_existing=True)

    def unpublish(self, publication_key: str) -> None:
        """Withdraw one sermon: tombstone its page, drop it from all discovery files,
        and delete its audio when no other published sermon uses the same content."""
        state = self._read_state(publication_key)
        if state is None:
            raise ModuleError(f"{self.name}: nothing published under {publication_key!r}")
        if state.get("state") == "withdrawn":
            return  # idempotent retry

        states = self._scan_states()
        self._assert_first_write_ownership()
        audio = state.get("audio") or {}
        digest = audio.get("sha256")
        external = bool(audio.get("external"))
        if digest and not external:
            still_used = any(
                s.get("state") == "published"
                and s.get("publication_key") != publication_key
                and (s.get("audio") or {}).get("sha256") == digest
                for s in states
            )
            if not still_used and audio.get("key"):
                self._store.delete(self._key(str(audio["key"])))

        now = self._clock().astimezone(UTC).isoformat()
        meta = state.get("metadata") or {}
        tombstone = {
            "schema": state.get("schema") or STATE_SCHEMA,
            "state": "withdrawn",
            "publication_key": publication_key,
            "slug": state.get("slug"),
            "canonical_path": state.get("canonical_path"),
            "service_date": state.get("service_date"),
            "metadata": {"title": meta.get("title")},
            "first_published_at": state.get("first_published_at"),
            "withdrawn_at": now,
        }
        self._write_state(publication_key, tombstone)

        states = [s if s.get("publication_key") != publication_key else tombstone for s in states]
        self._build_site(states, states_complete=True, verify_existing=False)
