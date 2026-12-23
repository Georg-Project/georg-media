# SPDX-License-Identifier: AGPL-3.0-only
"""WordPress sign-in mode: assertion verification, login flow, break-glass links."""

import base64
import hashlib
import hmac
import json
import re
import time
from base64 import b64decode
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from georg.core.config import GeorgConfig, load_config
from georg.core.secrets import SECRETS_KEY_ENV, generate_key
from georg.db import create_engine, upgrade
from georg.db.engine import database_path, session_factory
from georg.db.repositories import UserRepository
from georg.db.wordpress_auth_store import WordPressAuthRepository
from georg.web import create_app
from georg.web.app import _csp_origin
from georg.web.auth import CurrentUser, hash_password
from georg.web.wordpress_auth import (
    sign_in_url,
    sign_out_url,
    valid_return_url,
    verify_assertion,
    verify_sign_out_assertion,
)

SECRET = base64.urlsafe_b64encode(b"k" * 32).rstrip(b"=").decode()
PASSWORD = "correct horse battery"


def _payload(**changes: object) -> dict[str, object]:
    now = int(time.time())
    payload: dict[str, object] = {
        "v": 1,
        "kid": "test-key",
        "aud": "georg_sign_in",
        "wp_user_id": 7,
        "login": "editor",
        "display_name": "The Editor",
        "email": "editor@example.org",
        "role": "reviewer",
        "iat": now,
        "exp": now + 60,
        "state": "state-value-123456",
        "return": "http://testserver/login/callback",
        "jti": "unique-value-1234567",
    }
    payload.update(changes)
    return payload


def _assertion(payload: dict[str, object], secret: str = SECRET) -> str:
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    key = base64.urlsafe_b64decode(secret + "=" * (-len(secret) % 4))
    message = f"GEORG-AUTH-SHA256\n{payload['kid']}\n{payload_b64}".encode()
    signature = hmac.new(key, message, hashlib.sha256).hexdigest()
    return f"{payload_b64}.{signature}"


def test_verify_assertion_roundtrip() -> None:
    parsed = verify_assertion(_assertion(_payload()), key_id="test-key", secret=SECRET)
    assert parsed.wp_user_id == 7
    assert parsed.role == "reviewer"
    assert parsed.display_name == "The Editor"


@pytest.mark.parametrize(
    "mutation",
    [
        {"role": "superadmin"},
        {"exp": 1},
        {"v": 2},
        {"kid": "other"},
    ],
)
def test_verify_assertion_rejects(mutation: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="invalid WordPress assertion"):
        verify_assertion(_assertion(_payload(**mutation)), key_id="test-key", secret=SECRET)


def test_verify_assertion_accepts_bridge_0_5_without_audience() -> None:
    payload = _payload()
    del payload["aud"]
    parsed = verify_assertion(_assertion(payload), key_id="test-key", secret=SECRET)
    assert parsed.wp_user_id == 7


def test_verify_assertion_rejects_wrong_key() -> None:
    wrong = base64.urlsafe_b64encode(b"x" * 32).rstrip(b"=").decode()
    with pytest.raises(ValueError, match="invalid WordPress assertion"):
        verify_assertion(_assertion(_payload(), secret=wrong), key_id="test-key", secret=SECRET)


def test_verify_assertion_rejects_tampered() -> None:
    assertion = _assertion(_payload())
    payload_b64, signature = assertion.split(".")
    with pytest.raises(ValueError, match="invalid WordPress assertion"):
        verify_assertion(payload_b64 + "." + signature[::-1], key_id="test-key", secret=SECRET)


def test_valid_return_url() -> None:
    base = "https://georg.example.org"
    assert valid_return_url("https://georg.example.org/login/callback", base)
    assert not valid_return_url("https://evil.example.org/login/callback", base)
    assert not valid_return_url("https://georg.example.org.evil/login/callback", base)


def test_sign_in_url() -> None:
    url = sign_in_url(
        "https://www.example.org",
        state="abc",
        return_url="https://georg.example.org/login/callback",
        key_id="k1",
    )
    assert url.startswith("https://www.example.org/wp-admin/admin-post.php?")
    assert "action=georg_sign_in" in url and "state=abc" in url and "key_id=k1" in url


def test_sign_out_url_roundtrip() -> None:
    from urllib.parse import parse_qs, urlsplit

    url = sign_out_url(
        "https://www.example.org",
        return_url="https://georg.example.org/logged-out",
        key_id="test-key",
        secret=SECRET,
        wp_user_id=7,
        now=1_700_000_000,
    )
    parts = urlsplit(url)
    assert parts.path == "/wp-admin/admin-post.php"
    query = parse_qs(parts.query)
    assert query["action"] == ["georg_sign_out"]
    payload = verify_sign_out_assertion(
        query["assertion"][0], key_id="test-key", secret=SECRET, now=1_700_000_000
    )
    assert payload["aud"] == "georg_sign_out"
    assert payload["return"] == "https://georg.example.org/logged-out"
    assert payload["wp_user_id"] == 7
    assert payload["exp"] - payload["iat"] == 60


def test_sign_in_rejects_sign_out_audience() -> None:
    with pytest.raises(ValueError, match="invalid WordPress assertion"):
        verify_assertion(
            _assertion(_payload(aud="georg_sign_out")), key_id="test-key", secret=SECRET
        )


def _wp_config(tmp_path: Path) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path / "data",
        "inputs": [{"name": "drive", "type": "local_folder", "options": {"root": tmp_path}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "wordpress_auth": {
            "enabled": True,
            "site_url": "https://www.example.org",
            "key_id": "test-key",
            "key": SECRET,
            "allow_insecure_http": True,
        },
    })  # fmt: skip


@pytest.fixture
def client(engine: Engine, tmp_path: Path) -> Iterator[TestClient]:
    with session_factory(engine).begin() as s:
        UserRepository(s).add(
            "legacy", hash_password(PASSWORD), "admin", email="editor@example.org"
        )
    app = create_app(_wp_config(tmp_path), engine, secret_key="test-secret")
    with TestClient(app) as test_client:
        yield test_client


def _state(client: TestClient) -> str:
    response = client.get("/login/wordpress", follow_redirects=False)
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("https://www.example.org/wp-admin/admin-post.php")
    match = re.search(r"state=([^&]+)", location)
    assert match
    from urllib.parse import unquote

    return unquote(match.group(1))


def _callback(client: TestClient, state: str, **changes: object) -> object:
    assertion = _assertion(_payload(state=state, **changes))
    return client.get(f"/login/callback?assertion={assertion}", follow_redirects=False)


def test_login_offers_wordpress_and_local_password(client: TestClient) -> None:
    response = client.get("/login", follow_redirects=False)
    assert response.status_code == 200
    assert 'href="/login/wordpress' in response.text
    assert "Use a local password" in response.text
    redirect = client.get("/login/wordpress", follow_redirects=False)
    assert redirect.status_code == 303
    assert "georg_sign_in" in redirect.headers["location"]


def test_password_login_remains_break_glass_fallback(client: TestClient) -> None:
    page = client.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert token
    response = client.post(
        "/login",
        data={
            "csrf_token": token.group(1),
            "username": "legacy",
            "password": PASSWORD,
            "next": "/",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert client.get("/", follow_redirects=False).status_code == 200


def test_callback_logs_in_and_links_by_email(client: TestClient, engine: Engine) -> None:
    state = _state(client)
    response = _callback(client, state)
    assert response.status_code == 303
    assert client.get("/", follow_redirects=False).status_code == 200
    with session_factory(engine).begin() as s:
        user = UserRepository(s).by_external_id("7")
        assert user is not None
        assert user.username == "legacy"
        assert user.role == "reviewer"
        assert user.email == "editor@example.org"
        # the legacy account with the same email was linked, not duplicated
        assert UserRepository(s).by_username("editor") is None


def test_callback_keeps_the_wordpress_display_name(client: TestClient) -> None:
    state = _state(client)
    response = _callback(client, state)
    assert response.status_code == 303
    cookie = client.cookies.get("georg_session")
    assert cookie is not None
    from itsdangerous import TimestampSigner

    signed = TimestampSigner("test-secret").unsign(cookie)
    session = json.loads(b64decode(signed))
    assert session["wordpress_display_name"] == "The Editor"


def test_actor_name_qualifies_the_wordpress_display_name() -> None:
    user = CurrentUser(1, "editor", "reviewer", display_name="The Editor")
    assert user.actor_name == "The Editor (editor)"
    assert CurrentUser(1, "editor", "reviewer", display_name="editor").actor_name == "editor"
    assert CurrentUser(1, "editor", "reviewer").actor_name == "editor"


def test_callback_rejects_wrong_state(client: TestClient) -> None:
    _state(client)
    response = _callback(client, "a-different-state-value")
    assert response.status_code == 400
    assert client.get("/", follow_redirects=False).status_code == 303


def test_callback_rejects_replay(client: TestClient) -> None:
    state = _state(client)
    assertion = _assertion(_payload(state=state))
    first = client.get(f"/login/callback?assertion={assertion}", follow_redirects=False)
    assert first.status_code == 303
    client.post("/logout")
    state = _state(client)
    second = client.get(f"/login/callback?assertion={assertion}", follow_redirects=False)
    assert second.status_code == 400


def test_callback_role_none_is_refused(client: TestClient) -> None:
    state = _state(client)
    response = _callback(client, state, role="none", jti="another-unique-value", wp_user_id=9)
    assert response.status_code == 403
    assert client.get("/", follow_redirects=False).status_code == 303


def test_callback_creates_new_user(client: TestClient, engine: Engine) -> None:
    state = _state(client)
    response = _callback(
        client, state, wp_user_id=42, login="newbie", email="new@example.org", role="viewer"
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        user = UserRepository(s).by_external_id("42")
        assert user is not None and user.username == "newbie" and user.role == "viewer"


def test_admin_users_is_read_only(client: TestClient) -> None:
    state = _state(client)
    _callback(client, state, role="admin")
    page = client.get("/admin/users")
    assert page.status_code == 200
    assert "managed in WordPress" in page.text
    response = client.post("/admin/users", data={"username": "x", "role": "admin"})
    assert response.status_code == 403


def test_users_nav_link_is_hidden_in_wordpress_mode(client: TestClient) -> None:
    state = _state(client)
    _callback(client, state, role="admin")
    for path in ("/", "/services", "/activity", "/admin/settings"):
        page = client.get(path)
        assert page.status_code == 200
        assert 'href="/admin/users"' not in page.text, path


def test_logout_redirects_wordpress_session_to_bridge(client: TestClient) -> None:
    state = _state(client)
    _callback(client, state)
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/").text)
    assert token
    response = client.post("/logout", data={"csrf_token": token.group(1)}, follow_redirects=False)
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("https://www.example.org/wp-admin/admin-post.php?")
    assert "action=georg_sign_out" in location
    assert (
        "form-action 'self' https://www.example.org" in response.headers["content-security-policy"]
    )
    from urllib.parse import parse_qs, urlsplit

    assertion = parse_qs(urlsplit(location).query)["assertion"][0]
    payload = verify_sign_out_assertion(assertion, key_id="test-key", secret=SECRET)
    assert payload["return"] == "http://testserver/logged-out"
    assert payload["wp_user_id"] == 7
    assert client.get("/", follow_redirects=False).status_code == 303


def test_csp_origin_keeps_ascii_hostname_hyphens() -> None:
    assert _csp_origin("https://wp--staging.parish.example") == (
        "https://wp--staging.parish.example"
    )


def test_unicode_wordpress_host_is_punycode_in_csp(engine: Engine, tmp_path: Path) -> None:
    config = _wp_config(tmp_path)
    assert config.wordpress_auth is not None
    auth = config.wordpress_auth.model_copy(update={"site_url": "https://straße.example"})
    config = config.model_copy(update={"wordpress_auth": auth})
    app = create_app(config, engine, secret_key="test-secret")
    with TestClient(app) as test_client:
        response = test_client.get("/healthz")
    assert response.status_code == 200
    assert (
        "form-action 'self' https://xn--strae-oqa.example"
        in response.headers["content-security-policy"]
    )


def test_logged_out_is_reachable_anonymously(client: TestClient) -> None:
    response = client.get("/logged-out")
    assert response.status_code == 200
    assert "signed out of Georg Media and the website" in response.text
    assert "Also sign out" not in response.text


def test_break_glass_logout_keeps_local_behavior(client: TestClient, engine: Engine) -> None:
    import hashlib
    import secrets

    from georg.db.models import LoginToken
    from georg.db.types import utcnow

    token = secrets.token_urlsafe(32)
    with session_factory(engine).begin() as s:
        user = UserRepository(s).by_username("legacy")
        assert user is not None
        s.add(
            LoginToken(
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                user_id=user.id,
                expires_at=utcnow() + timedelta(minutes=10),
            )
        )
    assert client.get(f"/login/local/{token}", follow_redirects=False).status_code == 303
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/").text)
    assert csrf
    response = client.post("/logout", data={"csrf_token": csrf.group(1)})
    assert response.status_code == 200
    assert "wp-login.php?action=logout" in response.text
    assert "georg_sign_out" not in response.text


def test_role_recheck_ends_session_when_removed(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session older than an hour is re-checked against the bridge; 'none' ends it."""
    import httpx

    state = _state(client)
    assert _callback(client, state).status_code == 303

    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, object]:
            return {"georg_role": "none"}

        def raise_for_status(self) -> None:
            pass

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def get(self, url: str) -> FakeResponse:
            assert url.endswith("/wp-json/georg/v1/users/7/role")
            return FakeResponse()

    monkeypatch.setattr(httpx, "Client", FakeClient)
    # simulate more than an hour passing since the sign-in's role check
    import georg.web.app as web_app

    real_time = time.time
    monkeypatch.setattr(web_app.time, "time", lambda: real_time() + 3700)
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303  # session ended: back to login
    assert response.headers["location"].startswith("/login")


def test_role_recheck_applies_changed_role(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    state = _state(client)
    assert _callback(client, state).status_code == 303  # reviewer

    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, object]:
            return {"georg_role": "admin"}

        def raise_for_status(self) -> None:
            pass

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def get(self, url: str) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr(httpx, "Client", FakeClient)
    import georg.web.app as web_app

    real_time = time.time
    monkeypatch.setattr(web_app.time, "time", lambda: real_time() + 3700)
    assert client.get("/", follow_redirects=False).status_code == 200
    with session_factory(engine).begin() as s:
        assert UserRepository(s).by_external_id("7").role == "admin"  # type: ignore[union-attr]


def test_account_page_is_gone(client: TestClient) -> None:
    state = _state(client)
    _callback(client, state, role="admin")
    home = client.get("/")
    assert home.status_code == 200
    assert 'href="/account"' not in home.text
    assert client.get("/account").status_code == 404
    token = re.search(r'name="csrf-token" content="([^"]+)"', home.text)
    assert token
    csrf = token.group(1)
    for path, data in (
        ("/account/email", {"email": "x@example.org"}),
        ("/account/password", {"current": "a", "new": "b" * 12, "confirm": "b" * 12}),
    ):
        response = client.post(path, data={"csrf_token": csrf, **data})
        assert response.status_code == 404
    settings = client.get("/admin/settings")
    assert settings.status_code == 200
    assert 'href="/account"' not in settings.text


def test_dynamic_csp_form_action_reloads_without_rebuilding_app(
    engine: Engine, tmp_path: Path
) -> None:
    config = _wp_config(tmp_path)
    assert config.wordpress_auth is not None
    config = config.model_copy(
        update={"wordpress_auth": config.wordpress_auth.model_copy(update={"enabled": False})}
    )
    app = create_app(config, engine, secret_key="test-secret")
    with TestClient(app) as test_client:
        response = test_client.get("/healthz")
        csp = response.headers["content-security-policy"]
        assert "form-action 'self'" in csp
        assert "https://www.example.org" not in csp

        sessions = session_factory(engine)
        with sessions.begin() as session:
            repo = WordPressAuthRepository(session)
            current = repo.current_version()
            assert current is not None
            repo.save(
                enabled=True,
                site_url="https://one.example.org",
                key_id=current.key_id,
                key_ref=current.key_ref,
                allow_insecure_http=current.allow_insecure_http,
            )
        response = test_client.get("/healthz")
        assert (
            "form-action 'self' https://one.example.org"
            in response.headers["content-security-policy"]
        )

        with sessions.begin() as session:
            repo = WordPressAuthRepository(session)
            current = repo.current_version()
            assert current is not None
            repo.save(
                enabled=True,
                site_url="https://two.example.org",
                key_id=current.key_id,
                key_ref=current.key_ref,
                allow_insecure_http=current.allow_insecure_http,
            )
        response = test_client.get("/healthz")
        csp = response.headers["content-security-policy"]
        assert "form-action 'self' https://two.example.org" in csp
        assert "https://one.example.org" not in csp

        with sessions.begin() as session:
            repo = WordPressAuthRepository(session)
            current = repo.current_version()
            assert current is not None
            repo.save(
                enabled=False,
                site_url=current.site_url,
                key_id=current.key_id,
                key_ref=current.key_ref,
                allow_insecure_http=current.allow_insecure_http,
            )
        response = test_client.get("/healthz")
        csp = response.headers["content-security-policy"]
        assert "form-action 'self'" in csp
        assert "https://two.example.org" not in csp


def test_db_encrypted_key_supports_sign_in_out_role_refresh_and_admin_flags(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    app = create_app(_wp_config(tmp_path), engine, secret_key="test-secret")
    with TestClient(app) as test_client:
        assert test_client.get("/healthz").status_code == 200
        with session_factory(engine)() as session:
            current = WordPressAuthRepository(session).current_version()
            assert current is not None
            assert current.key_ref == "dbsecret:"
            assert current.secrets_ciphertext is not None
            assert SECRET.encode() not in current.secrets_ciphertext

        state = _state(test_client)
        assert _callback(test_client, state).status_code == 303
        with session_factory(engine)() as session:
            current = WordPressAuthRepository(session).current_version()
            assert current is not None and current.last_worked_at is not None

        class FakeResponse:
            def __init__(self, payload: dict[str, object]) -> None:
                self.status_code = 200
                self.payload = payload

            def json(self) -> dict[str, object]:
                return self.payload

            def raise_for_status(self) -> None:
                pass

        calls: list[str] = []

        class FakeClient:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *args: object) -> None:
                pass

            def get(self, url: str) -> FakeResponse:
                calls.append(url)
                if url.endswith("/georg/v1/users/7/role"):
                    return FakeResponse({"georg_role": "admin"})
                if url.endswith("/georg/v1/users"):
                    return FakeResponse({"users": [{"id": 7, "potential_admin": True}]})
                raise AssertionError(url)

        import httpx

        monkeypatch.setattr(httpx, "Client", FakeClient)
        import georg.web.app as web_app

        real_time = time.time
        monkeypatch.setattr(web_app.time, "time", lambda: real_time() + 3700)
        assert test_client.get("/", follow_redirects=False).status_code == 200
        with session_factory(engine)() as session:
            user = UserRepository(session).by_external_id("7")
            assert user is not None and user.role == "admin"

        users_page = test_client.get("/admin/users")
        assert users_page.status_code == 200
        assert "website admin, can give themselves Georg Media admin" in users_page.text
        assert any(url.endswith("/georg/v1/users") for url in calls)

        token = re.search(r'name="csrf_token" value="([^"]+)"', test_client.get("/").text)
        assert token
        response = test_client.post(
            "/logout", data={"csrf_token": token.group(1)}, follow_redirects=False
        )
        assert response.status_code == 303
        from urllib.parse import parse_qs, urlsplit

        assertion = parse_qs(urlsplit(response.headers["location"]).query)["assertion"][0]
        payload = verify_sign_out_assertion(assertion, key_id="test-key", secret=SECRET)
        assert payload["wp_user_id"] == 7


def test_last_worked_at_is_pinned_to_assertion_version(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert client.get("/healthz").status_code == 200
    sessions = session_factory(engine)
    with sessions() as session:
        first = WordPressAuthRepository(session).current_version()
        assert first is not None
        first_id = first.id

    import georg.web.app as web_app

    real_verify = web_app.verify_assertion

    def verify_and_change_config(*args: object, **kwargs: object) -> object:
        parsed = real_verify(*args, **kwargs)
        with sessions.begin() as session:
            repo = WordPressAuthRepository(session)
            current = repo.current_version()
            assert current is not None and current.id == first_id
            repo.save(
                enabled=True,
                site_url="https://newer.example.org",
                key_id=current.key_id,
                key_ref=current.key_ref,
                allow_insecure_http=current.allow_insecure_http,
            )
        return parsed

    monkeypatch.setattr(web_app, "verify_assertion", verify_and_change_config)
    state = _state(client)
    assert _callback(client, state).status_code == 303
    with sessions() as session:
        versions = list(WordPressAuthRepository(session).versions())
        assert len(versions) == 2
        newer, older = versions
        assert older.id == first_id and older.last_worked_at is not None
        assert newer.id != first_id and newer.last_worked_at is None


def _wordpress_toml(tmp_path: Path) -> Path:
    path = tmp_path / "georg.toml"
    root = tmp_path / "drive"
    root.mkdir(exist_ok=True)
    processors = "\n".join(
        f'[processors.{k}]\ntype = "unused"'
        for k in ("classifier", "detector", "transcriber", "formatter", "metadata")
    )
    path.write_text(
        f'instance = "test"\ndata_dir = "{tmp_path / "data"}"\n'
        f'[[inputs]]\nname = "drive"\ntype = "local_folder"\n'
        f'[inputs.options]\nroot = "{root}"\n\n{processors}\n'
        "[wordpress_auth]\n"
        "enabled = true\n"
        'site_url = "https://www.example.org"\n'
        'key_id = "test-key"\n'
        f'key = "{SECRET}"\n'
        "allow_insecure_http = true\n"
    )
    return path


def test_cli_disable_wordpress_takes_effect_live_and_status_hides_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from georg.cli import main
    from georg.db.models import AuditLog

    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    config_path = _wordpress_toml(tmp_path)
    monkeypatch.setenv("GEORG_CONFIG", str(config_path))
    config = load_config(config_path)
    db_path = database_path(config.data_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    upgrade(db_path)
    engine = create_engine(db_path)
    try:
        app = create_app(config, engine, secret_key="test-secret")
        with TestClient(app) as test_client:
            response = test_client.get("/login/wordpress", follow_redirects=False)
            assert response.status_code == 303
            assert (
                "form-action 'self' https://www.example.org"
                in response.headers["content-security-policy"]
            )

            assert main(["auth", "status"]) == 0
            status_out = capsys.readouterr().out
            assert "wordpress sign-in: enabled" in status_out
            assert "site_url: https://www.example.org" in status_out
            assert "key_id: test-key" in status_out
            assert "version: 1" in status_out
            assert "last_worked_at: never" in status_out
            assert "local password-capable admins: 0" in status_out
            assert SECRET not in status_out

            state = _state(test_client)
            assert _callback(test_client, state).status_code == 303
            assert test_client.get("/", follow_redirects=False).status_code == 200

            # Break-glass recovery must work even when the database-stored key can no
            # longer be decrypted (for example after losing the secrets key).
            monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
            assert main(["auth", "disable-wordpress"]) == 0
            captured = capsys.readouterr()
            assert "WordPress sign-in disabled (version 2)" in captured.out
            assert "could not be decrypted" in captured.err
            assert "no active admin has a local password" in captured.err
            assert "georg user add <username> --role admin" in captured.err
            assert "georg auth local-admin-link <username>" in captured.err
            assert SECRET not in captured.out + captured.err

            assert test_client.get("/", follow_redirects=False).status_code == 303

            response = test_client.get("/login", follow_redirects=False)
            assert response.status_code == 200
            assert "Wrong username or password" not in response.text
            csp = response.headers["content-security-policy"]
            assert "form-action 'self'" in csp
            assert "https://www.example.org" not in csp

        with session_factory(engine)() as session:
            current = WordPressAuthRepository(session).current_version()
            assert current is not None and not current.enabled and current.source == "cli"
            assert current.secrets_ciphertext is None
            audits = list(session.query(AuditLog).filter_by(action="wordpress_auth.disable"))
            assert len(audits) == 1
            assert audits[0].detail["via"] == "cli"
            assert SECRET not in repr(audits[0].detail)
            assert SECRET not in (audits[0].target or "")
    finally:
        engine.dispose()
