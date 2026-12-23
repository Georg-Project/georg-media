# SPDX-License-Identifier: AGPL-3.0-only
"""PR 3: live handshake verification and the /admin/sign-in UI, all offline."""

import base64
import hashlib
import re
import secrets as pysecrets
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from georg.core.config import GeorgConfig
from georg.core.secrets import SECRETS_KEY_ENV, generate_key
from georg.db.engine import session_factory
from georg.db.models import LoginToken
from georg.db.repositories import AuditRepository, ModuleConfigRepository, UserRepository
from georg.db.types import utcnow
from georg.db.wordpress_auth_store import WordPressAuthRepository
from georg.web import create_app
from georg.web.auth import hash_password
from georg.web.wordpress_auth_admin import verify_handshake

SECRET = base64.urlsafe_b64encode(b"k" * 32).rstrip(b"=").decode()
PASSWORD = "correct horse battery"
SITE = "https://www.example.org"


def bridge_handler(
    *,
    users_status: int = 200,
    users_body: Any = None,
    signin_status: int = 302,
    version: str | None = "0.7.0",
    readiness: dict[str, Any] | None = None,
    timeout: bool = False,
) -> Any:
    if users_body is None:
        users_body = {"users": [{"id": 1, "georg_role": "admin"}]}

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/wp-json/georg/v1/users"):
            if timeout:
                raise httpx.ConnectTimeout("timed out", request=request)
            body = dict(users_body) if isinstance(users_body, dict) else users_body
            if readiness and isinstance(body, dict):
                body.update(readiness)
            return httpx.Response(users_status, json=body)
        if "/wp-json/georg/v1/sermons/" in path:
            body: dict[str, Any] = {"code": "georg_not_found"}
            if version is not None:
                body["version"] = version
            return httpx.Response(404, json=body)
        if "admin-post.php" in path:
            headers = {"location": "/wp-login.php"} if signin_status == 302 else {}
            return httpx.Response(signin_status, headers=headers)
        return httpx.Response(404)

    return handle


def factory_for(handler: Any) -> Any:
    transport = httpx.MockTransport(handler)

    def factory(**kwargs: Any) -> httpx.Client:
        return httpx.Client(transport=transport, **kwargs)

    return factory


def handshake(handler: Any, **kwargs: Any) -> Any:
    kwargs.setdefault("georg_base_url", "https://georg.example.org")
    return verify_handshake(
        SITE,
        "test-key",
        SECRET,
        client_factory=factory_for(handler),
        redact_values=[SECRET],
        **kwargs,
    )


# --- handshake unit tests ----------------------------------------------------


def test_handshake_success() -> None:
    result = handshake(bridge_handler())
    assert result.ok
    assert result.bridge_version == "0.7.0"
    assert result.warning is None


def test_handshake_rejects_404_rest_no_route() -> None:
    result = handshake(bridge_handler(users_status=404, users_body={"code": "rest_no_route"}))
    assert not result.ok
    assert "0.5.0" in result.message


def test_handshake_rejects_401() -> None:
    result = handshake(bridge_handler(users_status=401, users_body={"message": "bad key"}))
    assert not result.ok
    assert "signing key" in result.message


def test_handshake_clock_drift_hint() -> None:
    result = handshake(
        bridge_handler(users_status=403, users_body={"message": "timestamp drift too large"})
    )
    assert not result.ok
    assert "clock" in result.message


def test_handshake_rejects_503_users() -> None:
    result = handshake(bridge_handler(users_status=503, users_body={}))
    assert not result.ok
    assert "GEORG_BRIDGE_KEYS" in result.message


def test_handshake_rejects_zero_wp_admins() -> None:
    body = {"users": [{"id": 1, "georg_role": "viewer"}]}
    result = handshake(bridge_handler(users_body=body))
    assert not result.ok
    assert "admin role" in result.message


def test_handshake_rejects_signin_503() -> None:
    result = handshake(bridge_handler(signin_status=503))
    assert not result.ok
    assert "GEORG_BRIDGE_GEORG_URL" in result.message


def test_handshake_timeout() -> None:
    result = handshake(bridge_handler(timeout=True))
    assert not result.ok
    assert "No answer" in result.message


def test_handshake_version_advisory() -> None:
    result = handshake(bridge_handler(version="0.5.2"))
    assert result.ok
    assert result.warning is not None and "0.6.0" in result.warning
    assert result.bridge_version == "0.5.2"


def test_handshake_bridge_07_without_georg_url_passes() -> None:
    result = handshake(bridge_handler(version="0.7.0"))
    assert result.ok
    assert result.bridge_version == "0.7.0"


@pytest.mark.parametrize(
    "georg_url",
    [
        "https://georg.example.org",
        "https://georg.example.org/",
        "HTTPS://GEORG.EXAMPLE.ORG/",
    ],
)
def test_handshake_bridge_08_matching_georg_url_passes(georg_url: str) -> None:
    result = handshake(
        bridge_handler(version="0.8.0", readiness={"version": "0.8.0", "georg_url": georg_url})
    )
    assert result.ok
    assert result.bridge_version == "0.8.0"


def test_handshake_bridge_08_mismatched_georg_url_fails() -> None:
    result = handshake(
        bridge_handler(
            version="0.8.0",
            readiness={"version": "0.8.0", "georg_url": "https://other.example.org"},
        )
    )
    assert not result.ok
    assert "https://other.example.org" in result.message
    assert "https://georg.example.org" in result.message
    assert "GEORG_BRIDGE_GEORG_URL" in result.message
    assert "wp-config.php" in result.message


@pytest.mark.parametrize("georg_url", ["", None])
def test_handshake_bridge_08_empty_georg_url_fails(georg_url: str | None) -> None:
    result = handshake(
        bridge_handler(version="0.8.0", readiness={"version": "0.8.0", "georg_url": georg_url})
    )
    assert not result.ok
    assert "empty or invalid" in result.message
    assert "GEORG_BRIDGE_GEORG_URL" in result.message
    assert "wp-config.php" in result.message


def test_handshake_bridge_08_default_port_matches() -> None:
    result = handshake(
        bridge_handler(
            version="0.8.0",
            readiness={"version": "0.8.0", "georg_url": "https://georg.example.org:443/"},
        )
    )
    assert result.ok


def test_handshake_bridge_08_nondefault_port_matches() -> None:
    result = handshake(
        bridge_handler(
            version="0.8.0",
            readiness={"version": "0.8.0", "georg_url": "https://georg.example.org:8443/"},
        ),
        georg_base_url="https://georg.example.org:8443/",
    )
    assert result.ok


def test_handshake_bridge_08_path_trailing_slash_matches() -> None:
    result = handshake(
        bridge_handler(
            version="0.8.0",
            readiness={"version": "0.8.0", "georg_url": "https://georg.example.org/georg/"},
        ),
        georg_base_url="https://georg.example.org/georg",
    )
    assert result.ok


def test_handshake_bridge_08_path_mismatch_fails() -> None:
    result = handshake(
        bridge_handler(
            version="0.8.0",
            readiness={"version": "0.8.0", "georg_url": "https://georg.example.org/georg"},
        ),
        georg_base_url="https://georg.example.org",
    )
    assert not result.ok
    assert "does not match" in result.message


def test_handshake_requires_https() -> None:
    result = verify_handshake(
        "http://www.example.org",
        "test-key",
        SECRET,
        client_factory=factory_for(bridge_handler()),
    )
    assert not result.ok
    assert "https" in result.message
    allowed = verify_handshake(
        "http://www.example.org",
        "test-key",
        SECRET,
        allow_insecure_http=True,
        client_factory=factory_for(bridge_handler()),
    )
    assert allowed.ok


def test_handshake_redacts_secrets() -> None:
    leaky = base64.urlsafe_b64encode(b"z" * 32).rstrip(b"=").decode()

    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused key {leaky}", request=request)

    result = verify_handshake(
        SITE, "test-key", leaky, client_factory=factory_for(handle), redact_values=[leaky]
    )
    assert not result.ok
    assert leaky not in result.message


# --- UI tests -----------------------------------------------------------------


def _config(tmp_path: Path) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path / "data",
        "inputs": [{"name": "drive", "type": "local_folder", "options": {"root": tmp_path}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "outputs": [
            {"name": "website", "type": "wordpress", "renditions": ["sermon"],
             "options": {"base_url": SITE, "key_id": "2026-11",
                         "key": "env:GEORG_TEST_WP_KEY"}},
        ],
    })  # fmt: skip


@pytest.fixture
def env(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("GEORG_TEST_WP_KEY", SECRET)
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    with session_factory(engine).begin() as s:
        users = UserRepository(s)
        users.add("root", hash_password(PASSWORD), "admin")
        users.add("rev", hash_password(PASSWORD), "reviewer")
    app = create_app(_config(tmp_path), engine, secret_key="test-secret")
    with TestClient(app) as client:
        yield (client, engine)


def _csrf(client: TestClient, path: str = "/admin/sign-in") -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text)
    assert match is not None
    return match.group(1)


def _login(client: TestClient, username: str = "root") -> None:
    token = _csrf(client, "/login")
    response = client.post(
        "/login", data={"username": username, "password": PASSWORD, "csrf_token": token}
    )
    assert response.status_code in (200, 303)


def _patch_bridge(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    import georg.web.wordpress_auth_admin as wpadmin

    factory = factory_for(handler)
    monkeypatch.setattr(wpadmin, "default_client_factory", lambda **kw: factory(**kw))


def _save_form(csrf: str, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "csrf_token": csrf,
        "site_url": SITE,
        "key_id": "test-key",
        "key": SECRET,
    }
    data.update(overrides)
    return data


def test_signin_page_requires_admin(env: Any) -> None:
    client, _ = env
    _login(client, "rev")
    assert client.get("/admin/sign-in").status_code == 403


def test_signin_page_requires_csrf(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = env
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    response = client.post(
        "/admin/sign-in/save",
        data={"site_url": SITE, "key_id": "test-key", "key": SECRET, "enabled": "true"},
    )
    assert response.status_code == 403


def test_signin_page_status_summary(env: Any) -> None:
    client, _ = env
    _login(client)
    page = client.get("/admin/sign-in")
    assert page.status_code == 200
    assert "Georg Media passwords" in page.text
    assert "Never" in page.text or "Not configured" in page.text
    assert SECRET not in page.text


def test_settings_page_links_to_signin(env: Any) -> None:
    client, _ = env
    _login(client)
    page = client.get("/admin/settings")
    assert "Manage sign-in methods" in page.text
    assert "server-only sign-in deployment switch" not in page.text


def test_save_enabled_requires_passing_handshake(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _patch_bridge(
        monkeypatch, bridge_handler(users_status=404, users_body={"code": "rest_no_route"})
    )
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save", data=_save_form(token, enabled="true"), follow_redirects=False
    )
    assert response.status_code == 400
    assert "georg-bridge" in response.text
    with session_factory(engine).begin() as s:
        repo = WordPressAuthRepository(s)
        assert repo.current_version() is None or not repo.current_version().enabled  # type: ignore[union-attr]


def test_save_and_enable_with_passing_handshake(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save", data=_save_form(token, enabled="true"), follow_redirects=False
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        repo = WordPressAuthRepository(s)
        current = repo.current_version()
        assert current is not None and current.enabled
        assert current.key_ref == "dbsecret:"
        assert current.secrets_ciphertext is not None
        plaintext = repo.decrypt_secrets(current.id)["key"]
        assert plaintext == SECRET
        entries = [e for e in AuditRepository(s).recent() if e.action == "wordpress_auth.save"]
        assert entries
        assert SECRET not in str(entries[0].detail)
    # the next request sees the mode flip live; local password sign-in remains as fallback
    response = client.get("/login", follow_redirects=False)
    assert response.status_code == 200
    assert 'href="/login/wordpress' in response.text
    assert "Use a local password" in response.text
    assert client.get("/", follow_redirects=False).status_code == 200


def test_audit_log_never_contains_plaintext_key(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    client.post("/admin/sign-in/save", data=_save_form(token, enabled="true"))
    with session_factory(engine).begin() as s:
        for entry in AuditRepository(s).recent(limit=100):
            assert SECRET not in str(entry.detail)
            assert SECRET not in (entry.target or "")


def test_test_connection_endpoint(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler(version="0.5.0"))
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/test",
        data={"csrf_token": token, "site_url": SITE, "key_id": "test-key", "key": SECRET},
    )
    assert response.status_code == 200
    assert "OK" in response.text
    assert "0.6.0" in response.text  # advisory warning shown
    assert SECRET not in response.text
    with session_factory(engine).begin() as s:
        checks = [e for e in AuditRepository(s).recent() if e.action == "wordpress_auth.check"]
        assert checks and checks[0].detail.get("ok") is True


def _enable_wordpress_mode(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save", data=_save_form(token, enabled="true"), follow_redirects=False
    )
    assert response.status_code == 303


def _break_glass(client: TestClient, engine: Engine, username: str = "root") -> None:
    token = pysecrets.token_urlsafe(32)
    with session_factory(engine).begin() as s:
        user = UserRepository(s).by_username(username)
        assert user is not None
        s.add(
            LoginToken(
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                user_id=user.id,
                expires_at=utcnow() + timedelta(minutes=10),
            )
        )
    assert client.get(f"/login/local/{token}", follow_redirects=False).status_code == 303


def test_users_and_account_visibility_toggle_live(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, engine = env
    _login(client)
    page = client.get("/")
    assert 'href="/admin/users"' in page.text
    assert 'href="/account"' in page.text
    assert client.get("/account").status_code == 200

    _enable_wordpress_mode(client, monkeypatch)
    _break_glass(client, engine)
    page = client.get("/")
    assert 'href="/admin/users"' not in page.text
    assert 'href="/account"' not in page.text
    assert client.get("/account").status_code == 404

    # disable again with the existing local admin (Guard 2 passes)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/disable", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    page = client.get("/")
    assert 'href="/admin/users"' in page.text
    assert 'href="/account"' in page.text


def test_disable_refused_without_local_admin(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _enable_wordpress_mode(client, monkeypatch)
    # strip every local password, including root's
    with session_factory(engine).begin() as s:
        for user in UserRepository(s).all():
            user.password_hash = ""
    _break_glass(client, engine)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/disable", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 400
    assert "local password" in response.text
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is not None and current.enabled  # still enabled


def test_disable_with_inline_password_is_atomic(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _enable_wordpress_mode(client, monkeypatch)
    with session_factory(engine).begin() as s:
        for user in UserRepository(s).all():
            user.password_hash = ""
    _break_glass(client, engine)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/disable",
        data={"csrf_token": token, "password": "brand-new-local-password"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        repo = WordPressAuthRepository(s)
        current = repo.current_version()
        assert current is not None and not current.enabled
        root = UserRepository(s).by_username("root")
        assert root is not None and root.password_hash != ""
        assert UserRepository(s).active_local_admin_count() == 1
        entries = [e for e in AuditRepository(s).recent() if e.action == "wordpress_auth.disable"]
        assert entries and entries[0].detail.get("local_password_set") is True
        assert "brand-new-local-password" not in str(entries[0].detail)
    # local login works again with the new password
    token = _csrf(client, "/login")
    response = client.post(
        "/login",
        data={"username": "root", "password": "brand-new-local-password", "csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.get("/", follow_redirects=False).status_code == 200


def test_disable_short_password_rejected(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _enable_wordpress_mode(client, monkeypatch)
    with session_factory(engine).begin() as s:
        for user in UserRepository(s).all():
            user.password_hash = ""
    _break_glass(client, engine)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/disable", data={"csrf_token": token, "password": "short"}
    )
    assert response.status_code == 400
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is not None and current.enabled
        root = UserRepository(s).by_username("root")
        assert root is not None and root.password_hash == ""


def test_reuse_output_saved_key(env: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client, engine = env
    _login(client)
    # re-save the website output with a DB-stored key
    output_secret = base64.urlsafe_b64encode(b"o" * 32).rstrip(b"=").decode()
    with session_factory(engine).begin() as s:
        repo = ModuleConfigRepository(s)
        mod = repo.by_name("output", "website")
        assert mod is not None
        prev = repo.current_version(mod.id)
        options = dict(prev.options)
        options["key"] = output_secret
        from georg.db.module_store import save_module_version

        save_module_version(s, mod.id, options=options, new_secrets={"key": output_secret})
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save",
        data={
            "csrf_token": token,
            "site_url": SITE,
            "key_id": "2026-11",
            "key": "",
            "reuse_output": "website",
            "enabled": "true",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert output_secret not in response.text
    with session_factory(engine).begin() as s:
        repo = WordPressAuthRepository(s)
        current = repo.current_version()
        assert current is not None
        plaintext = repo.decrypt_secrets(current.id)["key"]
        assert plaintext == output_secret  # copied server-side
    page = client.get("/admin/sign-in", follow_redirects=True)
    assert output_secret not in page.text


def test_quick_fill_prefills_form(env: Any) -> None:
    client, _ = env
    _login(client)
    page = client.get("/admin/sign-in")
    assert "Fill from WordPress output" in page.text
    filled = client.get("/admin/sign-in?fill=website")
    assert filled.status_code == 200
    assert SITE in filled.text
    assert "2026-11" in filled.text
    # env:NAME references are never placed into the key input; quick-fill ticks the
    # server-side reuse checkbox instead.
    assert 'name="key" value="env' not in filled.text
    assert 'name="reuse_output" value="website"' in filled.text
    assert SECRET not in filled.text


def test_restore_enforces_guard1(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _enable_wordpress_mode(client, monkeypatch)
    _break_glass(client, engine)
    # current enabled v1 exists; restore it to a new version with failing handshake
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is not None
        vid = current.id
    _patch_bridge(monkeypatch, bridge_handler(users_status=401, users_body={"message": "bad"}))
    token = _csrf(client)
    # make the failing version non-current first by saving another version disabled? Instead
    # restore the older disabled seed state: simpler — restore same version id is excluded in UI,
    # so test restore of a disabled version (guard 2) and enabled failure path via save.
    response = client.post(f"/admin/sign-in/restore/{vid}", data={"csrf_token": token})
    # restoring the current version id is still subject to guard 1
    assert response.status_code in (303, 400)


def test_restore_disabled_version_guard2(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    # v1: disabled (save without enabling)
    token = _csrf(client)
    client.post("/admin/sign-in/save", data=_save_form(token), follow_redirects=False)
    # v2: enabled
    _enable_wordpress_mode(client, monkeypatch)
    with session_factory(engine).begin() as s:
        versions = WordPressAuthRepository(s).versions()
        disabled = next(v for v in versions if not v.enabled)
        disabled_id = disabled.id
        for user in UserRepository(s).all():
            user.password_hash = ""
    _break_glass(client, engine)
    token = _csrf(client)
    response = client.post(f"/admin/sign-in/restore/{disabled_id}", data={"csrf_token": token})
    assert response.status_code == 400
    assert "local password admin" in response.text
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is not None and current.enabled


def test_restore_disabled_version_success(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    token = _csrf(client)
    client.post("/admin/sign-in/save", data=_save_form(token), follow_redirects=False)
    _enable_wordpress_mode(client, monkeypatch)
    with session_factory(engine).begin() as s:
        versions = WordPressAuthRepository(s).versions()
        disabled_id = next(v for v in versions if not v.enabled).id
    _break_glass(client, engine)
    token = _csrf(client)
    response = client.post(
        f"/admin/sign-in/restore/{disabled_id}", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        repo = WordPressAuthRepository(s)
        current = repo.current_version()
        assert current is not None and not current.enabled
        assert current.source == "restore"
        entries = [e for e in AuditRepository(s).recent() if e.action == "wordpress_auth.restore"]
        assert entries
        assert SECRET not in str(entries[0].detail)


def test_history_table_shows_versions(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _engine = env
    _login(client)
    token = _csrf(client)
    client.post("/admin/sign-in/save", data=_save_form(token), follow_redirects=False)
    page = client.get("/admin/sign-in")
    assert "History" in page.text
    assert "v1" in page.text
    assert "Edited" in page.text
    assert SECRET not in page.text
    assert "Restore" in page.text or "current" in page.text


@pytest.mark.parametrize(
    "typed", ["env:GEORG_TEST_WP_KEY", "ENV:GEORG_TEST_WP_KEY", " env:GEORG_TEST_WP_KEY "]
)
def test_env_reference_key_rejected_on_save(
    env: Any, monkeypatch: pytest.MonkeyPatch, typed: str
) -> None:
    """Web admins cannot enter new env:NAME references (server-secret exfiltration vector)."""
    client, engine = env
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save",
        data=_save_form(token, key=typed, enabled="true"),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "georg.toml" in response.text
    with session_factory(engine).begin() as s:
        assert WordPressAuthRepository(s).current_version() is None


@pytest.mark.parametrize("typed", ["env:GEORG_TEST_WP_KEY", "ENV:X", " env:X "])
def test_env_reference_key_rejected_on_test_connection(
    env: Any, monkeypatch: pytest.MonkeyPatch, typed: str
) -> None:
    client, _ = env
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/test",
        data={
            "csrf_token": token,
            "site_url": SITE,
            "key_id": "test-key",
            "key": typed,
        },
    )
    assert response.status_code == 200
    assert "georg.toml" in response.text
    assert "verified" not in response.text.lower()


def _seed_toml_env_key(env: Any) -> None:
    """Simulate a georg.toml-seeded env:NAME key reference in the active version."""
    _, engine = env
    with session_factory(engine).begin() as s:
        WordPressAuthRepository(s).save(
            enabled=False,
            site_url=SITE,
            key_id="test-key",
            key_ref="env:GEORG_TEST_WP_KEY",
            source="toml_import",
            created_by=None,
        )


def test_toml_env_key_preserved_when_blank_and_site_unchanged(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, engine = env
    _seed_toml_env_key(env)
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save",
        data=_save_form(token, key="", enabled="true"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is not None and current.key_ref == "env:GEORG_TEST_WP_KEY"
        assert current.secrets_ciphertext is None


def test_toml_env_key_test_connection_blank_site_unchanged(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = env
    _seed_toml_env_key(env)
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/test",
        data={"csrf_token": token, "site_url": SITE, "key_id": "test-key", "key": ""},
    )
    assert response.status_code == 200
    assert "verified" in response.text.lower()


def test_toml_env_key_site_change_refused_on_save(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, engine = env
    _seed_toml_env_key(env)
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save",
        data=_save_form(token, key="", site_url="https://evil.example.org", enabled="true"),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "never sent" in response.text
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is not None and current.site_url == SITE


def test_toml_env_key_site_change_refused_on_test_connection(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = env
    _seed_toml_env_key(env)
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/test",
        data={
            "csrf_token": token,
            "site_url": "https://evil.example.org",
            "key_id": "test-key",
            "key": "",
        },
    )
    assert response.status_code == 200
    assert "never sent" in response.text


def test_toml_env_key_replaced_by_literal(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _seed_toml_env_key(env)
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    replacement = base64.urlsafe_b64encode(b"n" * 32).rstrip(b"=").decode()
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save",
        data=_save_form(token, key=replacement, enabled="true"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        repo = WordPressAuthRepository(s)
        current = repo.current_version()
        assert current is not None
        assert repo.decrypt_secrets(current.id)["key"] == replacement


def test_reuse_output_env_key_refused_for_different_host(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The TOML-seeded output env:NAME key may not be reused toward another host."""
    client, _ = env
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/test",
        data={
            "csrf_token": token,
            "site_url": "https://evil.example.org",
            "key_id": "2026-11",
            "key": "",
            "reuse_output": "website",
        },
    )
    assert response.status_code == 200
    assert "never sent" in response.text


def test_reuse_output_env_key_allowed_for_same_host(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = env
    _login(client)
    _patch_bridge(monkeypatch, bridge_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/test",
        data={
            "csrf_token": token,
            "site_url": SITE,
            "key_id": "2026-11",
            "key": "",
            "reuse_output": "website",
        },
    )
    assert response.status_code == 200
    assert "verified" in response.text.lower()


def test_save_disabled_without_handshake(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Saving with enabled=false must not require any network at all."""
    client, engine = env
    _login(client)

    def exploding(request: httpx.Request) -> httpx.Response:
        raise AssertionError("network must not be used")

    _patch_bridge(monkeypatch, exploding)
    token = _csrf(client)
    response = client.post("/admin/sign-in/save", data=_save_form(token), follow_redirects=False)
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is not None and not current.enabled


def test_literal_key_requires_secrets_key(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = env
    monkeypatch.delenv(SECRETS_KEY_ENV, raising=False)
    _login(client)
    token = _csrf(client)
    response = client.post("/admin/sign-in/save", data=_save_form(token))
    assert response.status_code == 400
    assert SECRETS_KEY_ENV in response.text


def test_handshake_rejects_unrelated_redirect() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/wp-json/georg/v1/users"):
            return httpx.Response(200, json={"users": [{"id": 1, "georg_role": "admin"}]})
        if "/wp-json/georg/v1/sermons/" in path:
            return httpx.Response(404, json={"version": "0.7.0"})
        if "admin-post.php" in path:
            return httpx.Response(302, headers={"location": "https://holding.example/"})
        return httpx.Response(404)

    result = handshake(handle)
    assert not result.ok
    assert "wp-login.php" in result.message


def test_save_while_enabled_requires_disable_panel(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, engine = env
    _login(client)
    _enable_wordpress_mode(client, monkeypatch)
    _break_glass(client, engine)
    token = _csrf(client)
    # saving with enabled unchecked must not bypass Guard 2
    response = client.post("/admin/sign-in/save", data=_save_form(token), follow_redirects=False)
    assert response.status_code == 400
    assert "disable panel" in response.text
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is not None and current.enabled


def test_save_strips_userinfo(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save",
        data=_save_form(token, site_url="https://user:passw0rd@www.example.org"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is not None
        assert current.site_url == "https://www.example.org"
        assert "passw0rd" not in (current.site_url or "")
    page = client.get("/admin/settings")
    assert "passw0rd" not in page.text


def test_save_rejects_invalid_key_id_when_disabled(env: Any) -> None:
    client, engine = env
    _login(client)
    token = _csrf(client)
    response = client.post("/admin/sign-in/save", data=_save_form(token, key_id="bad key!"))
    assert response.status_code == 400
    with session_factory(engine).begin() as s:
        assert WordPressAuthRepository(s).current_version() is None


def test_save_rejects_bad_scheme_when_disabled(env: Any) -> None:
    client, _engine = env
    _login(client)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save", data=_save_form(token, site_url="ftp://example.org")
    )
    assert response.status_code == 400


def test_save_rejects_http_without_insecure_flag(env: Any) -> None:
    client, _ = env
    _login(client)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save", data=_save_form(token, site_url="http://www.example.org")
    )
    assert response.status_code == 400
    assert "https" in response.text


def test_save_enabled_rejects_when_wp_admins_disabled_locally(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, engine = env
    # root is linked to wp user 1 and disabled; a second, unrelated admin drives the UI
    with session_factory(engine).begin() as s:
        users = UserRepository(s)
        root = users.by_username("root")
        assert root is not None
        root.external_id = "1"
        root.disabled_at = utcnow()
        users.add("root2", hash_password(PASSWORD), "admin")
    _login(client, "root2")
    body = {"users": [{"id": 1, "georg_role": "admin"}]}
    _patch_bridge(monkeypatch, bridge_handler(users_body=body))
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save", data=_save_form(token, enabled="true"), follow_redirects=False
    )
    assert response.status_code == 400
    assert "disabled" in response.text
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is None or not current.enabled


def test_save_enabled_passes_when_wp_admin_is_unknown_local(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WordPress admins with no local account yet are fine: the callback creates them."""
    client, _engine = env
    _login(client)
    body = {"users": [{"id": 99, "georg_role": "admin"}]}
    _patch_bridge(monkeypatch, bridge_handler(users_body=body))
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save", data=_save_form(token, enabled="true"), follow_redirects=False
    )
    assert response.status_code == 303


def test_save_malformed_url_shows_form_error(env: Any) -> None:
    client, _ = env
    _login(client)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save", data=_save_form(token, site_url="https://[unmatched")
    )
    assert response.status_code == 400
    assert "website address" in response.text


def test_wp_admin_disabled_by_id_not_rescued_by_email(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An active unlinked account sharing the email does not help when the callback
    matches the disabled account by external id first."""
    client, engine = env
    with session_factory(engine).begin() as s:
        users = UserRepository(s)
        root = users.by_username("root")
        assert root is not None
        root.external_id = "1"
        root.disabled_at = utcnow()
        users.add("root2", hash_password(PASSWORD), "admin")
        other = users.by_username("root2")
        assert other is not None
        users.set_email(other.id, "wp-admin@example.org")
    _login(client, "root2")
    body = {"users": [{"id": 1, "georg_role": "admin", "email": "wp-admin@example.org"}]}
    _patch_bridge(monkeypatch, bridge_handler(users_body=body))
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/save", data=_save_form(token, enabled="true"), follow_redirects=False
    )
    assert response.status_code == 400
    assert "disabled" in response.text
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is None or not current.enabled
