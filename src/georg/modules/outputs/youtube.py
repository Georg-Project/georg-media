# SPDX-License-Identifier: AGPL-3.0-only
"""Video output: upload one video rendition to the church's own YouTube channel.

Uses church-owned BYO OAuth 2.0 credentials (an installed-app or web client plus
a long-lived refresh token) directly against Google's token endpoint and the
YouTube Data API v3 with plain `httpx`; there is no google-api-python-client
dependency. Videos upload with the resumable protocol, streamed in chunks so the
file never sits in memory.

Idempotency: when `request.existing` carries this target's video id, `publish`
updates that video's metadata instead of uploading a duplicate. `find_existing`
returns None by design: the Data API has no per-video custom property store,
`videos.list` cannot filter by anything but id, and scanning the uploads playlist
or calling `search.list` (100 quota units per call) on every publish would burn
the 10,000-unit daily quota in a handful of publishes. The publication key is
therefore tracked only in Georg's own database via the returned `ExternalRef`.
"""

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from georg.core.checks import CheckResult
from georg.core.config import OutputConfig, resolve_secret
from georg.core.errors import ConfigError, ModuleError
from georg.core.types import ArtifactRef, ExternalRef, PublicationRequest
from georg.media.video import VideoChapter, format_youtube_chapters

TYPE_NAME = "youtube"
TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
PLAYLIST_ITEMS_URL = "https://www.googleapis.com/youtube/v3/playlistItems"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
CHUNK_SIZE = 8 * 1024 * 1024
"""Resumable upload chunk size; YouTube requires multiples of 256 KiB except the last."""
MAX_UPLOAD_ATTEMPTS = 4

log = logging.getLogger(__name__)


class YouTubeOptions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    client_id: str = Field(min_length=1)
    """OAuth client id, usually "env:NAME"."""
    client_secret: str = Field(min_length=1)
    """OAuth client secret, usually "env:NAME" or a stored secret."""
    refresh_token: str = Field(min_length=1)
    """Long-lived refresh token for the church's channel, usually a stored secret."""
    video_mode: Literal["sermon_only", "sermon_and_readings"] = "sermon_and_readings"
    """Video render mode; `full_service` is deliberately not enabled yet."""
    video_rendition: str = "sermon_video"
    """Rendition name of the rendered MP4 in `PublicationRequest.files`."""
    privacy_status: Literal["private", "unlisted", "public"] = "unlisted"
    """Privacy of new uploads; defaults to unlisted so nothing goes public by accident."""
    category_id: str = "27"
    """YouTube video category; 27 is Education."""
    include_chapters: bool = True
    """Format `video_chapters` metadata into the description when present."""
    description_footer: str = ""
    """Optional footer appended to every description, e.g. the church website link."""
    playlist_id: str = ""
    """Optional playlist new uploads are added to."""
    tags: list[str] = Field(default_factory=list)
    intro_asset: str = ""
    """Managed asset reference for the intro clip (resolved to `intro_path`)."""
    outro_asset: str = ""
    """Managed asset reference for the outro clip (resolved to `outro_path`)."""
    intro_path: str = ""
    outro_path: str = ""
    video_bitrate_kbps: int = Field(default=3300, gt=0)
    draw_overlay_badges: bool = True
    transition_fade_ms: int = Field(default=500, ge=0)


def _token_refresh_needed(response: httpx.Response) -> bool:
    return response.status_code == 401


class YouTubeOutput:
    """`OutputTarget` of type "youtube"."""

    wants_transcript = False

    def __init__(
        self,
        config: OutputConfig,
        *,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        try:
            self.options = YouTubeOptions.model_validate(config.options)
        except ValidationError as exc:
            raise ConfigError(f"output {config.name!r}: {exc}") from exc
        opts = self.options
        if config.renditions and set(config.renditions) != {opts.video_rendition}:
            raise ConfigError(
                f"output {config.name!r} uploads rendition {opts.video_rendition!r} "
                f"but lists {list(config.renditions)}"
            )
        if config.transcript:
            raise ConfigError(f"output {config.name!r}: YouTube cannot publish transcripts")
        self.name = config.name
        self.renditions = frozenset({opts.video_rendition})
        self._client_id = resolve_secret(opts.client_id)
        self._client_secret = resolve_secret(opts.client_secret)
        self._refresh_token = resolve_secret(opts.refresh_token)
        self._client = http_client or httpx.Client(timeout=120.0)
        self._sleep = sleep
        self._token: str | None = None

    # -- auth ---------------------------------------------------------------

    def _refresh(self) -> str:
        try:
            response = self._client.post(
                TOKEN_URL,
                data={
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "refresh_token": self._refresh_token,
                    "grant_type": "refresh_token",
                },
            )
        except httpx.HTTPError as exc:
            raise ModuleError(
                f"output {self.name!r}: token refresh failed: {exc}", retryable=True
            ) from exc
        if response.status_code != 200:
            raise ModuleError(
                f"output {self.name!r}: token refresh rejected "
                f"({response.status_code}); check the OAuth client and refresh token",
                retryable=False,
            )
        token = response.json().get("access_token")
        if not isinstance(token, str) or not token:
            raise ModuleError(
                f"output {self.name!r}: token refresh returned no access token", retryable=True
            )
        self._token = token
        return token

    def _headers(self) -> dict[str, str]:
        if self._token is None:
            self._refresh()
        return {"Authorization": f"Bearer {self._token}"}

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One authenticated API call, retrying once after a forced token refresh on 401."""
        for attempt in range(2):
            try:
                response = self._client.request(method, url, headers=self._headers(), **kwargs)
            except httpx.HTTPError as exc:
                raise ModuleError(
                    f"output {self.name!r}: YouTube request failed: {exc}", retryable=True
                ) from exc
            if _token_refresh_needed(response) and attempt == 0:
                self._refresh()
                continue
            return response
        raise AssertionError("unreachable")

    @staticmethod
    def _raise_for_status(response: httpx.Response, name: str, what: str) -> None:
        if response.status_code < 400:
            return
        reasons = ""
        try:
            errors = response.json().get("error", {}).get("errors", [])
            reasons = ",".join(str(e.get("reason", "")) for e in errors)
        except (ValueError, AttributeError):
            pass
        quota = "quota" in reasons.lower()
        retryable = response.status_code == 429 or response.status_code >= 500 or quota
        raise ModuleError(
            f"output {name!r}: {what} failed ({response.status_code} {reasons})",
            retryable=retryable,
        )

    # -- checks -------------------------------------------------------------

    def check(self) -> CheckResult:
        try:
            response = self._request(
                "GET", CHANNELS_URL, params={"part": "snippet", "mine": "true"}
            )
            self._raise_for_status(response, self.name, "channel lookup")
        except ModuleError as exc:
            return CheckResult(False, str(exc))
        items = response.json().get("items") or []
        if not items:
            return CheckResult(False, "Token refreshed, but the account has no YouTube channel.")
        title = items[0].get("snippet", {}).get("title", "?")
        return CheckResult(True, f"Connected to YouTube channel {title!r}.")

    # -- metadata -----------------------------------------------------------

    def _title(self, request: PublicationRequest) -> str:
        meta = request.metadata
        if meta.title:
            return meta.title
        return f"{request.service_date.isoformat()} service"

    def _description(self, request: PublicationRequest) -> str:
        meta = request.metadata
        parts: list[str] = []
        if meta.summary:
            parts.append(meta.summary)
        details = []
        if meta.preacher:
            details.append(f"Preacher: {meta.preacher}")
        if meta.scripture:
            details.append(f"Scripture: {', '.join(meta.scripture)}")
        if meta.occasion:
            details.append(meta.occasion)
        details.append(f"Service date: {request.service_date.isoformat()}")
        parts.append("\n".join(details))
        if self.options.include_chapters:
            raw = meta.extra.get("video_chapters")
            if raw:
                try:
                    chapters = [VideoChapter.model_validate(c) for c in raw]
                except ValidationError as exc:
                    raise ModuleError(
                        f"output {self.name!r}: invalid video_chapters metadata: {exc}"
                    ) from exc
                parts.append(format_youtube_chapters(chapters))
        if self.options.description_footer:
            parts.append(self.options.description_footer)
        return "\n\n".join(parts)

    def _snippet(self, request: PublicationRequest) -> dict[str, Any]:
        snippet: dict[str, Any] = {
            "title": self._title(request),
            "description": self._description(request),
            "categoryId": self.options.category_id,
        }
        if self.options.tags:
            snippet["tags"] = list(self.options.tags)
        return snippet

    @staticmethod
    def _ref(name: str, video_id: str) -> ExternalRef:
        return ExternalRef(
            target=name,
            external_id=video_id,
            url=f"https://www.youtube.com/watch?v={video_id}",
        )

    # -- publishing ---------------------------------------------------------

    def find_existing(self, publication_key: str) -> ExternalRef | None:
        """Always None: the Data API cannot query videos by a custom key, and scanning
        the channel or calling `search.list` (100 quota units per call) on every publish
        would exhaust the daily quota. Georg tracks the video id in `ExternalRef`."""
        return None

    def publish(self, request: PublicationRequest) -> ExternalRef:
        existing = request.existing
        if existing is not None and existing.target == self.name:
            return self._update(existing.external_id, request)
        artifact = self._artifact(request)
        video_id = self._upload(artifact.path, request)
        if self.options.playlist_id:
            # A lost video id here would make the retry upload a duplicate copy, so
            # insertion failure is logged rather than raised; the next publish of
            # this service updates metadata and retries the insertion.
            try:
                self._add_to_playlist(video_id)
            except ModuleError:
                log.warning(
                    "youtube: video %s uploaded but playlist insertion failed",
                    video_id,
                    exc_info=True,
                )
        return self._ref(self.name, video_id)

    def _update(self, video_id: str, request: PublicationRequest) -> ExternalRef:
        # Only the snippet is updated: re-sending `status` would silently flip a video
        # the channel owner made private on YouTube back to the configured visibility.
        body = {"id": video_id, "snippet": self._snippet(request)}
        response = self._request("PUT", VIDEOS_URL, params={"part": "snippet"}, json=body)
        self._raise_for_status(response, self.name, f"metadata update of video {video_id}")
        if self.options.playlist_id:
            self._add_to_playlist(video_id)
        return self._ref(self.name, video_id)

    def _artifact(self, request: PublicationRequest) -> ArtifactRef:
        try:
            return request.files[self.options.video_rendition]
        except KeyError:
            raise ModuleError(
                f"output {self.name!r}: request has no {self.options.video_rendition!r} rendition"
            ) from None

    def _initiate_upload(self, request: PublicationRequest, size: int) -> str:
        metadata = {
            "snippet": self._snippet(request),
            "status": {"privacyStatus": self.options.privacy_status},
        }
        return self._initiate(size, metadata)

    def _initiate(self, size: int, metadata: dict[str, Any], _retried: bool = False) -> str:
        body = json.dumps(metadata).encode()
        headers = {
            **self._headers(),
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "video/mp4",
            "X-Upload-Content-Length": str(size),
        }
        try:
            response = self._client.post(
                UPLOAD_URL,
                params={"uploadType": "resumable", "part": "snippet,status"},
                content=body,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise ModuleError(
                f"output {self.name!r}: resumable upload initiation failed: {exc}",
                retryable=True,
            ) from exc
        if _token_refresh_needed(response) and not _retried:
            self._refresh()
            return self._initiate(size, metadata, _retried=True)
        self._raise_for_status(response, self.name, "resumable upload initiation")
        location: str | None = response.headers.get("Location")
        if not location:
            raise ModuleError(
                f"output {self.name!r}: resumable upload initiation returned no upload URL",
                retryable=True,
            )
        return location

    def _upload(self, path: Path, request: PublicationRequest) -> str:
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ModuleError(f"output {self.name!r}: cannot read {path}: {exc}") from exc
        location = self._initiate_upload(request, size)
        offset = 0
        attempts = 0
        while offset < size:
            with path.open("rb") as f:
                f.seek(offset)
                block = f.read(min(CHUNK_SIZE, size - offset))
            end = offset + len(block) - 1
            try:
                response = self._client.put(
                    location,
                    content=block,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Range": f"bytes {offset}-{end}/{size}",
                    },
                )
            except httpx.HTTPError:
                attempts += 1
                if attempts >= MAX_UPLOAD_ATTEMPTS:
                    raise ModuleError(
                        f"output {self.name!r}: video upload failed after {attempts} attempts",
                        retryable=True,
                    ) from None
                self._sleep(2.0 * attempts)
                continue
            if response.status_code in (200, 201):
                data = response.json()
                video_id = data.get("id")
                if not isinstance(video_id, str) or not video_id:
                    raise ModuleError(
                        f"output {self.name!r}: upload completed but returned no video id",
                        retryable=True,
                    )
                return video_id
            if response.status_code == 308:
                # Resumable incomplete: resume where the server says it stopped.
                range_header = response.headers.get("Range", "")
                if range_header.startswith("bytes=0-"):
                    offset = int(range_header.removeprefix("bytes=0-")) + 1
                else:
                    offset = end + 1
                attempts = 0
                continue
            if response.status_code == 429 or response.status_code >= 500:
                attempts += 1
                if attempts >= MAX_UPLOAD_ATTEMPTS:
                    raise ModuleError(
                        f"output {self.name!r}: video upload failed "
                        f"({response.status_code}) after {attempts} attempts",
                        retryable=True,
                    )
                self._sleep(2.0 * attempts)
                continue
            self._raise_for_status(response, self.name, "video upload")
        raise ModuleError(
            f"output {self.name!r}: upload stream ended before the video was complete",
            retryable=True,
        )

    def _add_to_playlist(self, video_id: str) -> None:
        body = {
            "snippet": {
                "playlistId": self.options.playlist_id,
                "resourceId": {"kind": "youtube#video", "videoId": video_id},
            }
        }
        response = self._request("POST", PLAYLIST_ITEMS_URL, params={"part": "snippet"}, json=body)
        # A video already in the playlist is a benign 409 duplicate error.
        if response.status_code == 409:
            return
        self._raise_for_status(response, self.name, "playlist insertion")
