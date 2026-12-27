# SPDX-License-Identifier: AGPL-3.0-only
"""Offline /admin/marq settings, OAuth state, and connection tests."""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from georg.core.config import GeorgConfig
from georg.core.secrets import SECRETS_KEY_ENV, generate_key
from georg.db.engine import session_factory
from georg.db.marq_store import MARQ_SETTINGS_KEY, MarqRepository
from georg.db.models import SettingOverride
from georg.db.repositories import UserRepository
from georg.web import create_app
from georg.web.auth import hash_password

PASSWORD = "correct horse battery"


def _config(tmp_path: Path) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path / "data",
        "inputs": [{"name": "drive", "type": "local_folder", "options": {"root": tmp_path}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "outputs": [],
    })  # fmt: skip


def marq_handler(calls: list[str]) -> Any:
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host + request.url.path)
        if request.url.host == "users.app.marq.com" and request.url.path == "/oauth2/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "expires_in": 3600,
                },
            )
        if request.url.path == "/v1/folders":
            return httpx.Response(200, json={"folders": [{"id": "f1", "name": "Bulletins"}]})
        if request.url.path == "/v1/projects":
            return httpx.Response(
                200,
                json={"projects": [{"id": "p1", "title": "January 4, 2026 Bulletin"}]},
            )
        return httpx.Response(404)

    return handle


@pytest.fixture
def env(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    calls: list[str] = []
    transport = httpx.MockTransport(marq_handler(calls))
    with session_factory(engine).begin() as session:
        UserRepository(session).add("root", hash_password(PASSWORD), "admin")
    app = create_app(_config(tmp_path), engine, secret_key="test-secret", marq_transport=transport)
    with TestClient(app) as client:
        yield client, engine, calls


def _csrf(client: TestClient, path: str = "/admin/marq") -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text)
    assert match is not None
    return match.group(1)


def _login(client: TestClient) -> None:
    token = _csrf(client, "/login")
    response = client.post(
        "/login",
        data={"username": "root", "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code in (200, 303)


def _save(client: TestClient) -> None:
    token = _csrf(client)
    response = client.post(
        "/admin/marq/settings",
        data={
            "csrf_token": token,
            "client_id": "client-1",
            "client_secret": "secret-1",
            "token_mode": "account",
            "folder_id": "folder-1",
            "dpi": "150",
            "enabled": "true",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_settings_page_requires_login(env: Any) -> None:
    client, _engine, _calls = env
    response = client.get("/admin/marq", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_save_settings_encrypted_and_secret_not_rendered(env: Any) -> None:
    client, engine, _calls = env
    _login(client)
    response = client.get("/admin/marq")
    assert response.status_code == 200
    assert "Connect Marq" in response.text
    _save(client)
    with session_factory(engine)() as session:
        row = session.get(SettingOverride, MARQ_SETTINGS_KEY)
        assert row is not None
        assert "secret-1" not in str(row.value)
    page = client.get("/admin/marq").text
    assert "secret-1" not in page
    assert "Saved" in page
    with session_factory(engine)() as session:
        settings = MarqRepository(session).load()
    assert settings.enabled
    assert settings.client_id == "client-1"
    assert settings.client_secret == "secret-1"
    assert settings.folder_id == "folder-1"

    token = _csrf(client)
    kept = client.post(
        "/admin/marq/settings",
        data={
            "csrf_token": token,
            "client_id": "client-1",
            "client_secret": "",
            "token_mode": "user",
            "folder_id": "folder-1",
            "dpi": "300",
            "enabled": "true",
        },
        follow_redirects=False,
    )
    assert kept.status_code == 303
    with session_factory(engine)() as session:
        updated = MarqRepository(session).load()
    assert updated.client_secret == "secret-1"
    assert updated.token_mode == "user"
    assert updated.dpi == "300"


def test_connect_launch_and_callback_csrf_state(env: Any) -> None:
    client, engine, calls = env
    _login(client)
    _save(client)
    token = _csrf(client)
    launched = client.post(
        "/admin/marq/connect", data={"csrf_token": token}, follow_redirects=False
    )
    assert launched.status_code == 303
    location = launched.headers["location"]
    parts = urlsplit(location)
    assert parts.scheme == "https"
    assert parts.netloc == "app.marq.com"
    assert parts.path == "/oauth2/authorizeAccount"
    query = parse_qs(parts.query)
    state = query["state"][0]
    csp = client.get("/admin/marq").headers["content-security-policy"]
    assert "form-action 'self' https://app.marq.com" in csp
    assert query["client_id"] == ["client-1"]
    assert query["scope"] == ["project.content:readonly project.content.export offline_access"]

    bad = client.get("/admin/marq/callback?code=code-1&state=wrong-state", follow_redirects=False)
    assert bad.status_code == 303
    assert not calls

    # A wrong-state attempt leaves the legitimate pending state usable.
    good = client.get(f"/admin/marq/callback?code=code-1&state={state}", follow_redirects=False)
    assert good.status_code == 303
    assert calls == ["users.app.marq.com/oauth2/token"]
    with session_factory(engine)() as session:
        settings = MarqRepository(session).load()
    assert settings.access_token == "access-1"
    assert settings.refresh_token == "refresh-1"
    assert settings.expires_at is not None


def test_test_connection_lists_folders_and_projects(env: Any) -> None:
    client, _engine, calls = env
    _login(client)
    _save(client)
    token = _csrf(client)
    launched = client.post(
        "/admin/marq/connect", data={"csrf_token": token}, follow_redirects=False
    )
    state = parse_qs(urlsplit(launched.headers["location"]).query)["state"][0]
    client.get(f"/admin/marq/callback?code=code-1&state={state}", follow_redirects=False)
    calls.clear()

    token = _csrf(client)
    response = client.post("/admin/marq/test", data={"csrf_token": token})
    assert response.status_code == 200
    assert "Bulletins" in response.text
    assert "January 4, 2026 Bulletin" in response.text
    assert calls == ["api.marq.com/v1/folders", "api.marq.com/v1/projects"]


def test_disconnect_clears_tokens(env: Any) -> None:
    client, engine, _calls = env
    _login(client)
    _save(client)
    token = _csrf(client)
    launched = client.post(
        "/admin/marq/connect", data={"csrf_token": token}, follow_redirects=False
    )
    state = parse_qs(urlsplit(launched.headers["location"]).query)["state"][0]
    client.get(f"/admin/marq/callback?code=code-1&state={state}", follow_redirects=False)

    token = _csrf(client)
    response = client.post(
        "/admin/marq/disconnect", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    with session_factory(engine)() as session:
        settings = MarqRepository(session).load()
    assert settings.configured
    assert not settings.authorized


def test_ordinary_settings_still_save_after_marq_setup(env: Any) -> None:
    client, _engine, _calls = env
    _login(client)
    _save(client)
    token = _csrf(client, "/admin/settings")
    response = client.post(
        "/admin/settings",
        data={"csrf_token": token, "key": "retention.days", "value": "45"},
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_settings_can_be_replaced_after_encryption_key_loss(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, engine, _calls = env
    _login(client)
    _save(client)
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())

    token = _csrf(client)
    response = client.post(
        "/admin/marq/settings",
        data={
            "csrf_token": token,
            "client_id": "client-new",
            "client_secret": "secret-new",
            "token_mode": "account",
            "folder_id": "",
            "dpi": "150",
            "enabled": "true",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory(engine)() as session:
        settings = MarqRepository(session).load()
    assert settings.client_id == "client-new"
    assert settings.client_secret == "secret-new"


def test_changing_marq_client_clears_prior_grant(env: Any) -> None:
    client, engine, _calls = env
    _login(client)
    _save(client)
    token = _csrf(client)
    launched = client.post(
        "/admin/marq/connect", data={"csrf_token": token}, follow_redirects=False
    )
    state = parse_qs(urlsplit(launched.headers["location"]).query)["state"][0]
    client.get(f"/admin/marq/callback?code=code-1&state={state}", follow_redirects=False)

    token = _csrf(client)
    response = client.post(
        "/admin/marq/settings",
        data={
            "csrf_token": token,
            "client_id": "client-2",
            "client_secret": "",
            "token_mode": "account",
            "folder_id": "folder-1",
            "dpi": "150",
            "enabled": "true",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory(engine)() as session:
        settings = MarqRepository(session).load()
    assert settings.client_id == "client-2"
    assert settings.client_secret == "secret-1"
    assert not settings.authorized


def test_blank_form_does_not_erase_unreadable_marq_settings(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, engine, _calls = env
    _login(client)
    _save(client)
    with session_factory(engine)() as session:
        before = MarqRepository(session).row().value
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())

    token = _csrf(client)
    response = client.post(
        "/admin/marq/settings",
        data={
            "csrf_token": token,
            "client_id": "",
            "client_secret": "",
            "token_mode": "account",
            "folder_id": "",
            "dpi": "150",
        },
    )
    assert response.status_code == 400
    assert "enter both the client ID and client secret" in response.text
    with session_factory(engine)() as session:
        assert MarqRepository(session).row().value == before
