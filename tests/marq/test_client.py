# SPDX-License-Identifier: AGPL-3.0-only
"""Offline Marq OAuth and REST client tests."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from georg.marq.client import (
    MAX_PDF_BYTES,
    MarqClient,
    MarqExportError,
    authorize_url,
    exchange_code,
)


def test_authorize_url_account() -> None:
    url = authorize_url(
        token_mode="account",
        client_id="client-1",
        redirect_uri="https://georg.example.org/admin/marq/callback",
        state="state-1",
    )
    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "app.marq.com"
    assert parts.path == "/oauth2/authorizeAccount"
    query = parse_qs(parts.query)
    assert query["response_type"] == ["code"]
    assert query["client_id"] == ["client-1"]
    assert query["scope"] == ["project.content:readonly project.content.export offline_access"]
    assert query["redirect_uri"] == ["https://georg.example.org/admin/marq/callback"]
    assert query["state"] == ["state-1"]


def test_authorize_url_user() -> None:
    url = authorize_url(
        token_mode="user", client_id="client-1", redirect_uri="https://x/callback", state="s"
    )
    assert urlsplit(url).path == "/oauth2/authorize"


def test_exchange_code() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://users.app.marq.com/oauth2/token"
        seen.update(httpx.QueryParams(request.content.decode()))
        return httpx.Response(
            200,
            json={"access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 3600},
        )

    tokens = exchange_code(
        client_id="client-1",
        client_secret="secret-1",
        code="code-1",
        redirect_uri="https://georg.example.org/admin/marq/callback",
        transport=httpx.MockTransport(handler),
    )
    assert tokens.access_token == "access-1"
    assert tokens.refresh_token == "refresh-1"
    assert tokens.expires_at is not None
    assert seen["grant_type"] == "authorization_code"
    assert seen["client_id"] == "client-1"
    assert seen["client_secret"] == "secret-1"
    assert seen["code"] == "code-1"


def test_refresh_rotates_and_persists_before_api_call() -> None:
    events: list[tuple[str | None, ...]] = []

    def persist(
        access: str, refresh: str, expires_at: datetime | None, expected_refresh: str
    ) -> None:
        events.append(("persist", access, expected_refresh))
        assert access == "access-2"
        assert refresh == "refresh-2"
        assert expires_at is not None

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "users.app.marq.com":
            body = httpx.QueryParams(request.content.decode())
            assert body["grant_type"] == "refresh_token"
            assert body["refresh_token"] == "refresh-1"
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "expires_in": 3600,
                },
            )
        assert request.url.path == "/v1/projects"
        events.append(("api", request.headers.get("authorization")))
        return httpx.Response(200, json={"projects": [{"id": "p1", "title": "Bulletin"}]})

    with MarqClient(
        client_id="client-1",
        client_secret="secret-1",
        access_token="access-1",
        refresh_token="refresh-1",
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
        persist_tokens=persist,
        transport=httpx.MockTransport(handler),
    ) as client:
        projects = client.list_projects()
    assert [project["id"] for project in projects] == ["p1"]
    assert events == [("persist", "access-2", "refresh-1"), ("api", "Bearer access-2")]


def test_second_refresh_uses_rotated_grant_as_expected_token() -> None:
    expected: list[str] = []
    grants: list[str] = []

    def persist(
        access: str, refresh: str, expires_at: datetime | None, expected_refresh: str
    ) -> None:
        expected.append(expected_refresh)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "users.app.marq.com":
            body = httpx.QueryParams(request.content.decode())
            grants.append(body["refresh_token"])
            number = len(grants) + 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-{number}",
                    "refresh_token": f"refresh-{number}",
                    "expires_in": 0,
                },
            )
        return httpx.Response(200, json={"projects": []})

    with MarqClient(
        client_id="client-1",
        client_secret="secret-1",
        access_token="access-1",
        refresh_token="refresh-1",
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
        persist_tokens=persist,
        transport=httpx.MockTransport(handler),
    ) as client:
        client.list_projects()
        client.list_projects()
    assert grants == ["refresh-1", "refresh-2"]
    assert expected == ["refresh-1", "refresh-2"]


def test_folders_projects_and_export_pdf(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/v1/folders":
            assert request.url.params["parent"] == "home"
            return httpx.Response(200, json={"folders": [{"id": "f1", "name": "Bulletins"}]})
        if request.url.path == "/v1/projects":
            assert request.url.params["parent"] == "f1"
            return httpx.Response(
                200, json={"projects": [{"id": "p1", "title": "January 4, 2026 Bulletin"}]}
            )
        if request.url.path == "/v1/projects/p1/exportJobs":
            assert request.method == "POST"
            assert request.content == b'{"fileType":"PDF","dpi":"150"}'
            return httpx.Response(200, json={"id": "job-1"})
        if request.url.path == "/v1/exportJobs/job-1":
            polls = calls.count("/v1/exportJobs/job-1")
            if polls == 1:
                return httpx.Response(200, json={"status": "running"})
            return httpx.Response(
                200,
                json={
                    "status": "complete",
                    "downloadUrl": "https://download.example.org/bulletin.pdf",
                },
            )
        if request.url.path == "/bulletin.pdf":
            return httpx.Response(200, content=b"%PDF-1.4\n")
        return httpx.Response(404)

    def persist(
        access: str, refresh: str, expires_at: datetime | None, expected_refresh: str
    ) -> None:
        raise AssertionError("unexpired token should not refresh")

    with MarqClient(
        client_id="client-1",
        client_secret="secret-1",
        access_token="access-1",
        refresh_token="refresh-1",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        persist_tokens=persist,
        transport=httpx.MockTransport(handler),
        poll_interval=0,
    ) as client:
        assert client.list_folders() == [{"id": "f1", "name": "Bulletins"}]
        assert client.list_projects(parent="f1")[0]["id"] == "p1"
        out = client.export_pdf("p1", tmp_path / "bulletin.pdf", dpi="150")
    assert out.read_bytes() == b"%PDF-1.4\n"
    assert calls == [
        "/v1/folders",
        "/v1/projects",
        "/v1/projects/p1/exportJobs",
        "/v1/exportJobs/job-1",
        "/v1/exportJobs/job-1",
        "/bulletin.pdf",
    ]


def test_download_rejects_non_https(tmp_path: Path) -> None:
    with (
        MarqClient(
            client_id="client-1",
            client_secret="secret-1",
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            persist_tokens=lambda *_args: None,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"pdf")),
        ) as client,
        pytest.raises(MarqExportError, match="https"),
    ):
        client.download_pdf("http://download.example.org/bulletin.pdf", tmp_path / "x.pdf")


def test_download_enforces_size_cap(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"x" * (MAX_PDF_BYTES + 1),
            headers={"content-length": str(MAX_PDF_BYTES + 1)},
        )

    with (
        MarqClient(
            client_id="client-1",
            client_secret="secret-1",
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            persist_tokens=lambda *_args: None,
            transport=httpx.MockTransport(handler),
        ) as client,
        pytest.raises(MarqExportError, match="25 MiB"),
    ):
        client.download_pdf("https://download.example.org/big.pdf", tmp_path / "big.pdf")
    assert not (tmp_path / "big.pdf").exists()


def test_export_polling_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "running"})

    with (
        MarqClient(
            client_id="client-1",
            client_secret="secret-1",
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            persist_tokens=lambda *_args: None,
            transport=httpx.MockTransport(handler),
            poll_interval=0,
            poll_timeout=0,
        ) as client,
        pytest.raises(MarqExportError, match="did not finish"),
    ):
        client.wait_for_export("job-1")


def test_export_polling_uses_bounded_backoff() -> None:
    polls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        polls += 1
        if polls < 4:
            return httpx.Response(200, json={"status": "running"})
        return httpx.Response(
            200, json={"status": "complete", "downloadUrl": "https://download.example.org/x.pdf"}
        )

    with MarqClient(
        client_id="client-1",
        client_secret="secret-1",
        access_token="access-1",
        refresh_token="refresh-1",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        persist_tokens=lambda *_args: None,
        transport=httpx.MockTransport(handler),
        poll_interval=0.1,
        max_poll_interval=0.25,
        sleep=sleeps.append,
    ) as client:
        assert client.wait_for_export("job-1") == "https://download.example.org/x.pdf"
    assert sleeps == [0.1, 0.2, 0.25]
