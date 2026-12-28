# SPDX-License-Identifier: AGPL-3.0-only
import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from georg.core.config import OutputConfig
from georg.core.contracts import OutputTarget
from georg.core.errors import ConfigError, ModuleError
from georg.core.types import ArtifactRef, ExternalRef, PublicationRequest, SermonMetadata
from georg.modules.outputs.youtube import (
    CHANNELS_URL,
    CHUNK_SIZE,
    PLAYLIST_ITEMS_URL,
    TOKEN_URL,
    UPLOAD_URL,
    VIDEOS_URL,
    YouTubeOutput,
)

KEY = "georg:test:service:1:youtube"
VIDEO_ID = "vid123abc"


def make_output(handler: Any, **options: Any) -> YouTubeOutput:
    opts = {
        "client_id": "cid",
        "client_secret": "cs",
        "refresh_token": "rt",
        **options,
    }
    config = OutputConfig(
        name="youtube",
        type="youtube",
        options=opts,
        renditions=(options.get("video_rendition", "sermon_video"),),
    )
    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=5.0)
    return YouTubeOutput(config, http_client=client, sleep=lambda _: None)


def request(tmp_path: Path, size: int = 1024, **update: Any) -> PublicationRequest:
    content = bytes(range(256)) * (size // 256 + 1)
    content = content[:size]
    path = tmp_path / "sermon_video.mp4"
    path.write_bytes(content)
    ref = ArtifactRef(
        path=path,
        sha256=hashlib.sha256(content).hexdigest(),
        size=len(content),
        mime="video/mp4",
    )
    req = PublicationRequest(
        publication_key=KEY,
        service_date=date(2026, 11, 1),
        metadata=SermonMetadata(title="Test sermon", preacher="A. Preacher"),
        files={"sermon_video": ref},
    )
    return req.model_copy(update=update)


def token_ok(req: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})


class UploadServer:
    """Minimal resumable-upload fake recording every request."""

    def __init__(self, video_id: str = VIDEO_ID, chunk_fail_once: bool = False) -> None:
        self.video_id = video_id
        self.chunk_fail_once = chunk_fail_once
        self.requests: list[httpx.Request] = []
        self.chunk_bodies: list[bytes] = []
        self._failed = False

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.url.host == "oauth2.googleapis.com":
            return token_ok(req)
        if req.url.path == "/upload/youtube/v3/videos" and req.method == "POST":
            assert req.url.params["uploadType"] == "resumable"
            return httpx.Response(
                200, headers={"Location": "https://upload.example.test/session/xyz"}
            )
        if req.url.host == "upload.example.test" and req.method == "PUT":
            if self.chunk_fail_once and not self._failed:
                self._failed = True
                return httpx.Response(500, json={})
            self.chunk_bodies.append(req.content)
            content_range = req.headers["Content-Range"]
            total = int(content_range.rsplit("/", 1)[1])
            end = int(content_range.split("-")[1].split("/")[0])
            if end < total - 1:
                return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})
            return httpx.Response(200, json={"id": self.video_id})
        if req.url.path == "/youtube/v3/playlistItems":
            return httpx.Response(200, json={"id": "pli1"})
        if req.url.path == "/youtube/v3/videos" and req.method == "PUT":
            return httpx.Response(200, json={"id": json.loads(req.content)["id"]})
        return httpx.Response(404, json={})


def test_conforms_to_output_target(tmp_path: Path) -> None:
    server = UploadServer()
    out = make_output(server)
    assert isinstance(out, OutputTarget)
    assert out.renditions == frozenset({"sermon_video"}) and not out.wants_transcript
    assert out.find_existing(KEY) is None


def test_token_refresh_and_auth_error(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(401, json={})

    out = make_output(handler)
    result = out.check()
    assert not result.ok and "token refresh" in result.message


def test_token_refresh_rejected_after_retry(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return token_ok(req)
        return httpx.Response(401, json={})

    out = make_output(handler)
    result = out.check()
    assert not result.ok


def test_chunked_resumable_upload(tmp_path: Path) -> None:
    server = UploadServer()
    out = make_output(server, playlist_id="PLxyz")
    size = CHUNK_SIZE + 12345  # forces two chunks
    req = request(tmp_path, size=size)
    ref = out.publish(req)
    assert ref.external_id == VIDEO_ID
    assert ref.url == f"https://www.youtube.com/watch?v={VIDEO_ID}"
    content = req.files["sermon_video"].path.read_bytes()
    assert b"".join(server.chunk_bodies) == content
    ranges = [r.headers["Content-Range"] for r in server.requests if r.method == "PUT"]
    assert ranges[0].startswith("bytes 0-")
    assert ranges[-1].endswith(f"/{size}")
    # playlist insertion happened
    assert any(r.url.path == "/youtube/v3/playlistItems" for r in server.requests)


def test_upload_transient_failure_is_retryable(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return token_ok(req)
        if req.method == "PUT":
            return httpx.Response(500, json={})
        return httpx.Response(200, headers={"Location": "https://upload.example.test/s"})

    out = make_output(handler)
    with pytest.raises(ModuleError) as excinfo:
        out.publish(request(tmp_path, size=100))
    assert excinfo.value.retryable


def test_upload_recovers_from_one_transient_failure(tmp_path: Path) -> None:
    server = UploadServer(chunk_fail_once=True)
    out = make_output(server)
    ref = out.publish(request(tmp_path, size=100))
    assert ref.external_id == VIDEO_ID


def test_existing_video_updates_metadata_without_upload(tmp_path: Path) -> None:
    put_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return token_ok(req)
        if req.url.path == "/youtube/v3/videos" and req.method == "PUT":
            put_bodies.append(json.loads(req.content))
            return httpx.Response(200, json={"id": VIDEO_ID})
        return httpx.Response(404, json={})

    out = make_output(handler)
    req = request(
        tmp_path,
        existing=ExternalRef(target="youtube", external_id=VIDEO_ID),
    )
    ref = out.publish(req)
    assert ref.external_id == VIDEO_ID
    (body,) = put_bodies
    assert body["id"] == VIDEO_ID
    assert body["snippet"]["title"] == "Test sermon"
    # updates touch only the snippet: privacy set on YouTube is never reapplied
    assert "status" not in body
    # no upload-session initiation: no duplicate video


def test_chapters_formatted_into_description(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return token_ok(req)
        if req.url.path == "/upload/youtube/v3/videos" and req.method == "POST":
            seen["metadata"] = json.loads(req.content)
            return httpx.Response(200, headers={"Location": "https://upload.example.test/s"})
        if req.method == "PUT":
            return httpx.Response(200, json={"id": VIDEO_ID})
        return httpx.Response(404, json={})

    out = make_output(handler, description_footer="https://church.example.test", tags=["sermon"])
    req = request(tmp_path, size=100)
    meta = req.metadata.model_copy(
        update={
            "extra": {
                "video_chapters": [
                    {"start_ms": 0, "title": "Reading"},
                    {"start_ms": 65000, "title": "Sermon"},
                ]
            }
        }
    )
    req = req.model_copy(update={"metadata": meta})
    out.publish(req)
    description = seen["metadata"]["snippet"]["description"]
    assert "0:00 Reading" in description
    assert "1:05 Sermon" in description
    assert "https://church.example.test" in description
    assert seen["metadata"]["snippet"]["tags"] == ["sermon"]
    assert seen["metadata"]["snippet"]["categoryId"] == "27"
    assert seen["metadata"]["status"]["privacyStatus"] == "unlisted"


def test_chapters_excluded_when_disabled(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return token_ok(req)
        if req.method == "POST":
            seen["metadata"] = json.loads(req.content)
            return httpx.Response(200, headers={"Location": "https://upload.example.test/s"})
        if req.method == "PUT":
            return httpx.Response(200, json={"id": VIDEO_ID})
        return httpx.Response(404, json={})

    out = make_output(handler, include_chapters=False)
    req = request(tmp_path, size=100)
    meta = req.metadata.model_copy(
        update={"extra": {"video_chapters": [{"start_ms": 0, "title": "Sermon"}]}}
    )
    out.publish(req.model_copy(update={"metadata": meta}))
    assert "Sermon\n" not in seen["metadata"]["snippet"]["description"]
    assert "0:00" not in seen["metadata"]["snippet"]["description"]


def test_check_success_reports_channel_title(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return token_ok(req)
        assert req.url.path == "/youtube/v3/channels"
        assert req.url.params["mine"] == "true"
        return httpx.Response(200, json={"items": [{"snippet": {"title": "St. Paul's"}}]})

    out = make_output(handler)
    result = out.check()
    assert result.ok and "St. Paul's" in result.message


def test_check_failure_without_channel(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return token_ok(req)
        return httpx.Response(200, json={"items": []})

    out = make_output(handler)
    assert not out.check().ok


def test_full_service_mode_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        make_output(lambda r: httpx.Response(500), video_mode="full_service")


def test_quota_error_is_retryable(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return token_ok(req)
        return httpx.Response(403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}})

    out = make_output(handler)
    req = request(tmp_path, existing=ExternalRef(target="youtube", external_id=VIDEO_ID))
    with pytest.raises(ModuleError) as excinfo:
        out.publish(req)
    assert excinfo.value.retryable


def test_playlist_failure_after_upload_still_returns_ref(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return token_ok(req)
        if req.url.path == "/youtube/v3/playlistItems":
            return httpx.Response(403, json={"error": {"errors": [{"reason": "forbidden"}]}})
        if req.method == "POST":
            return httpx.Response(200, headers={"Location": "https://upload.example.test/s"})
        if req.method == "PUT":
            return httpx.Response(200, json={"id": VIDEO_ID})
        return httpx.Response(404, json={})

    out = make_output(handler, playlist_id="PLxyz")
    ref = out.publish(request(tmp_path, size=100))
    assert ref.external_id == VIDEO_ID


def test_constants_are_youtube_endpoints() -> None:
    assert TOKEN_URL == "https://oauth2.googleapis.com/token"
    assert UPLOAD_URL.startswith("https://www.googleapis.com/upload/youtube/v3")
    assert VIDEOS_URL == "https://www.googleapis.com/youtube/v3/videos"
    assert PLAYLIST_ITEMS_URL == "https://www.googleapis.com/youtube/v3/playlistItems"
    assert CHANNELS_URL == "https://www.googleapis.com/youtube/v3/channels"
