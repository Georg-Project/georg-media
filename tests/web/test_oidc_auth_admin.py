# SPDX-License-Identifier: AGPL-3.0-only
"""PR 3: unified /admin/sign-in OIDC UI, Guard 1 verification, Guard 2, restore — offline."""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from georg.core.config import GEORG_PLATFORM_OIDC_ISSUER, GeorgConfig
from georg.core.secrets import DB_SECRET_PLACEHOLDER, SECRETS_KEY_ENV, generate_key
from georg.db.engine import session_factory
from georg.db.models import AuditLog
from georg.db.oidc_auth_store import OidcAuthRepository
from georg.db.repositories import UserRepository
from georg.db.wordpress_auth_store import WordPressAuthRepository
from georg.web import create_app
from georg.web.auth import hash_password
from georg.web.oidc_auth_admin import verify_oidc_connection

PASSWORD = "correct horse battery"
ISSUER = "https://id.example.org"
CLIENT_ID = "georg-media-test"
CLIENT_SECRET = "test-client-secret-0123456789abcdef"


def oidc_handler(
    *,
    discovery_status: int = 200,
    issuer: str = ISSUER,
    endpoints: dict[str, str] | None = None,
    drop_endpoints: tuple[str, ...] = (),
    end_session: bool = True,
    s256: bool = True,
    advertise_methods: bool = True,
    jwks_status: int = 200,
    jwks_keys: list[dict[str, Any]] | None = None,
    token_error: str = "invalid_grant",
    timeout: bool = False,
) -> Any:
    if endpoints is None:
        endpoints = {
            "authorization_endpoint": ISSUER + "/authorize",
            "token_endpoint": ISSUER + "/token",
            "jwks_uri": ISSUER + "/jwks",
        }
    if jwks_keys is None:
        jwks_keys = [{"kid": "rsa-1", "alg": "RS256", "kty": "RSA", "use": "sig"}]

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if timeout:
            raise httpx.ConnectTimeout("timed out", request=request)
        if path.endswith("/.well-known/openid-configuration"):
            document: dict[str, Any] = {"issuer": issuer, **endpoints}
            for name in drop_endpoints:
                document.pop(name, None)
            if end_session:
                document["end_session_endpoint"] = ISSUER + "/logout"
            if advertise_methods:
                document["code_challenge_methods_supported"] = ["S256"] if s256 else ["plain"]
            return httpx.Response(discovery_status, json=document)
        if path.endswith("/jwks"):
            return httpx.Response(jwks_status, json={"keys": jwks_keys})
        if path.endswith("/token"):
            return httpx.Response(400, json={"error": token_error})
        return httpx.Response(404)

    return handle


def factory_for(handler: Any) -> Any:
    transport = httpx.MockTransport(handler)

    def factory(**kwargs: Any) -> httpx.Client:
        return httpx.Client(transport=transport, **kwargs)

    return factory


def check(handler: Any, secret: str | None = CLIENT_SECRET, **kwargs: Any) -> Any:
    return verify_oidc_connection(
        ISSUER,
        CLIENT_ID,
        secret,
        client_factory=factory_for(handler),
        redact_values=[CLIENT_SECRET],
        **kwargs,
    )


# --- Guard 1 verification unit tests ------------------------------------------


def test_verify_happy_path() -> None:
    result = check(oidc_handler())
    assert result.ok
    assert [s.ok for s in result.steps] == [True, True, True, True]
    assert not result.advisories


def test_verify_no_end_session_is_advisory() -> None:
    result = check(oidc_handler(end_session=False))
    assert result.ok
    assert any("end_session_endpoint" in note for note in result.advisories)


def test_verify_unadvertised_s256_is_advisory() -> None:
    result = check(oidc_handler(advertise_methods=False))
    assert result.ok
    assert any("code_challenge_methods_supported" in note for note in result.advisories)


def test_verify_advertised_without_s256_fails() -> None:
    result = check(oidc_handler(s256=False))
    assert not result.ok
    assert "S256" in result.message


def test_verify_invalid_client_fails() -> None:
    result = check(oidc_handler(token_error="invalid_client"))
    assert not result.ok
    assert "invalid_client" in result.message


def test_verify_unauthorized_client_fails() -> None:
    result = check(oidc_handler(token_error="unauthorized_client"))
    assert not result.ok
    assert "unauthorized_client" in result.message


def test_verify_unexpected_probe_error_fails() -> None:
    result = check(oidc_handler(token_error="temporarily_unavailable"))
    assert not result.ok
    assert "temporarily_unavailable" in result.message


def test_verify_issuer_mismatch_fails() -> None:
    result = check(oidc_handler(issuer="https://other.example.org"))
    assert not result.ok
    assert "does not exactly match" in result.message


@pytest.mark.parametrize("missing", ["authorization_endpoint", "token_endpoint", "jwks_uri"])
def test_verify_missing_endpoint_fails(missing: str) -> None:
    result = check(oidc_handler(drop_endpoints=(missing,)))
    assert not result.ok
    assert missing in result.message


def test_verify_non_https_endpoint_fails() -> None:
    endpoints = {
        "authorization_endpoint": ISSUER + "/authorize",
        "token_endpoint": "http://insecure.example.org/token",
        "jwks_uri": ISSUER + "/jwks",
    }
    result = check(oidc_handler(endpoints=endpoints))
    assert not result.ok
    assert "not https" in result.message


def test_verify_discovery_http_error_fails() -> None:
    result = check(oidc_handler(discovery_status=500))
    assert not result.ok
    assert "500" in result.message


def test_verify_jwks_empty_fails() -> None:
    result = check(oidc_handler(jwks_keys=[]))
    assert not result.ok
    assert "signing-keys" in result.message or "JWKS" in result.message


def test_verify_jwks_unreachable_fails() -> None:
    result = check(oidc_handler(jwks_status=404))
    assert not result.ok


def test_verify_timeout() -> None:
    result = check(oidc_handler(timeout=True))
    assert not result.ok
    assert "No answer" in result.message


def test_verify_rejects_non_https_issuer() -> None:
    result = verify_oidc_connection(
        "http://id.example.org",
        CLIENT_ID,
        CLIENT_SECRET,
        client_factory=factory_for(oidc_handler()),
    )
    assert not result.ok
    assert "https" in result.message


def test_verify_redacts_secret() -> None:
    leaky = CLIENT_SECRET

    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused secret {leaky}", request=request)

    result = verify_oidc_connection(
        ISSUER,
        CLIENT_ID,
        leaky,
        client_factory=factory_for(handle),
        redact_values=[leaky],
    )
    assert not result.ok
    assert leaky not in result.message
    for step in result.steps:
        assert leaky not in step.detail


# --- UI tests ------------------------------------------------------------------


def _config(tmp_path: Path) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path / "data",
        "inputs": [{"name": "drive", "type": "local_folder", "options": {"root": tmp_path}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "outputs": [],
    })  # fmt: skip


@pytest.fixture
def env(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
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


def _patch_idp(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    import georg.web.oidc_auth_admin as oidcadmin

    factory = factory_for(handler)
    monkeypatch.setattr(oidcadmin, "default_oidc_client_factory", lambda **kw: factory(**kw))


def _oidc_form(csrf: str, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "csrf_token": csrf,
        "oidc_mode": "custom",
        "issuer_url": ISSUER,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }
    data.update(overrides)
    return data


def _save_enabled(client: TestClient, monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> Any:
    _patch_idp(monkeypatch, oidc_handler())
    token = _csrf(client)
    return client.post(
        "/admin/sign-in/oidc/save",
        data=_oidc_form(token, enabled="true", attest_admin="true", **overrides),
        follow_redirects=False,
    )


def _strip_passwords(engine: Engine) -> None:
    """Remove every local password, simulating an OIDC-only deployment."""
    with session_factory(engine).begin() as s:
        for user in UserRepository(s).all():
            UserRepository(s).set_password(user.id, "")


def test_oidc_save_requires_admin(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = env
    _login(client, "rev")
    _patch_idp(monkeypatch, oidc_handler())
    token = _csrf(client, "/login")
    response = client.post("/admin/sign-in/oidc/save", data=_oidc_form(token))
    assert response.status_code == 403


def test_oidc_routes_require_csrf(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = env
    _login(client)
    _patch_idp(monkeypatch, oidc_handler())
    for path, data in (
        ("/admin/sign-in/oidc/save", {"oidc_mode": "custom"}),
        ("/admin/sign-in/oidc/test", {"issuer_url": ISSUER}),
        ("/admin/sign-in/oidc/disable", {}),
        ("/admin/sign-in/oidc/restore/1", {}),
    ):
        assert client.post(path, data=data).status_code == 403, path


def test_signin_page_shows_oidc_section(env: Any) -> None:
    client, _ = env
    _login(client)
    page = client.get("/admin/sign-in")
    assert page.status_code == 200
    assert "OIDC sign-in" in page.text
    assert GEORG_PLATFORM_OIDC_ISSUER in page.text
    assert "/login/oidc/callback" in page.text
    assert CLIENT_SECRET not in page.text


def test_save_enabled_requires_attestation(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _patch_idp(monkeypatch, oidc_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/save",
        data=_oidc_form(token, enabled="true"),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "admin" in response.text.lower()
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        assert repo.current_version() is None or not repo.current_version().enabled  # type: ignore[union-attr]


def test_save_enabled_requires_passing_check(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _patch_idp(monkeypatch, oidc_handler(token_error="invalid_client"))
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/save",
        data=_oidc_form(token, enabled="true", attest_admin="true"),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "invalid_client" in response.text
    assert CLIENT_SECRET not in response.text
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        assert repo.current_version() is None or not repo.current_version().enabled  # type: ignore[union-attr]


def test_save_and_enable_with_passing_check(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    response = _save_enabled(client, monkeypatch)
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        current = repo.current_version()
        assert current is not None and current.enabled
        assert current.provider == "custom"
        assert current.issuer_url == ISSUER
        assert current.client_id == CLIENT_ID
        assert current.client_secret_ref == DB_SECRET_PLACEHOLDER
        plaintext = repo.decrypt_secrets(current.id)["client_secret"]
        assert plaintext == CLIENT_SECRET
        actions = [row.action for row in s.scalars(select(AuditLog)).all()]
        assert "oidc_auth.save" in actions
        assert "oidc_auth.check" in actions
        for row in s.scalars(select(AuditLog)).all():
            assert CLIENT_SECRET not in str(row.detail)


def test_georg_preset_requires_org_id(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = env
    _login(client)
    _patch_idp(monkeypatch, oidc_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/save",
        data=_oidc_form(
            token,
            oidc_mode="georg",
            issuer_url=GEORG_PLATFORM_OIDC_ISSUER,
            enabled="true",
            attest_admin="true",
        ),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "org" in response.text.lower()


def test_disabled_selector_preserves_config(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    token = _csrf(client)
    # Disabling via the selector is refused while enabled; use the disable panel instead.
    response = client.post(
        "/admin/sign-in/oidc/save",
        data=_oidc_form(token, oidc_mode="disabled", client_secret=""),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "disable panel" in response.text
    # Disable properly, then saving the Disabled selector keeps the stored config.
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/disable", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/save",
        data={"csrf_token": token, "oidc_mode": "disabled"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        current = repo.current_version()
        assert current is not None
        assert not current.enabled
        assert current.issuer_url == ISSUER
        assert current.client_id == CLIENT_ID
        assert current.client_secret_ref == DB_SECRET_PLACEHOLDER
        assert repo.decrypt_secrets(current.id)["client_secret"] == CLIENT_SECRET


def test_blank_secret_keeps_stored_secret(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    response = _save_enabled(client, monkeypatch, client_secret="")
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        current = repo.current_version()
        assert current is not None
        assert repo.decrypt_secrets(current.id)["client_secret"] == CLIENT_SECRET


def test_literal_secret_rejected_without_secrets_key(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = env
    monkeypatch.delenv(SECRETS_KEY_ENV)
    _login(client)
    _patch_idp(monkeypatch, oidc_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/save",
        data=_oidc_form(token),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert SECRETS_KEY_ENV in response.text


def test_clear_secret_switches_to_public(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    response = _save_enabled(client, monkeypatch, client_secret="", clear_secret="true")
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        current = repo.current_version()
        assert current is not None
        assert current.client_secret_ref is None
        assert current.secrets_ciphertext is None


@pytest.mark.parametrize(
    "typed",
    ["env:GEORG_TEST_OIDC_SECRET", "ENV:GEORG_TEST_OIDC_SECRET", " env:GEORG_TEST_OIDC_SECRET "],
)
def test_env_ref_secret_rejected_on_save(
    env: Any, monkeypatch: pytest.MonkeyPatch, typed: str
) -> None:
    """Web admins cannot enter new env:NAME references (server-secret exfiltration vector)."""
    client, engine = env
    monkeypatch.setenv("GEORG_TEST_OIDC_SECRET", CLIENT_SECRET)
    _login(client)
    response = _save_enabled(client, monkeypatch, client_secret=typed)
    assert response.status_code == 400
    assert "georg.toml" in response.text
    with session_factory(engine).begin() as s:
        assert OidcAuthRepository(s).current_version() is None


@pytest.mark.parametrize("typed", ["env:GEORG_TEST_OIDC_SECRET", "ENV:X", " env:X "])
def test_env_ref_secret_rejected_on_test_connection(
    env: Any, monkeypatch: pytest.MonkeyPatch, typed: str
) -> None:
    client, _ = env
    monkeypatch.setenv("GEORG_TEST_OIDC_SECRET", CLIENT_SECRET)
    _login(client)
    _patch_idp(monkeypatch, oidc_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/test",
        data={
            "csrf_token": token,
            "issuer_url": ISSUER,
            "client_id": CLIENT_ID,
            "client_secret": typed,
        },
    )
    assert response.status_code == 200
    assert "georg.toml" in response.text


def _seed_toml_env_secret(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate a georg.toml-seeded env:NAME reference in the active version."""
    _, engine = env
    monkeypatch.setenv("GEORG_TEST_OIDC_SECRET", CLIENT_SECRET)
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        repo.save(
            enabled=True,
            provider="custom",
            issuer_url=ISSUER,
            client_id=CLIENT_ID,
            client_secret_ref="env:GEORG_TEST_OIDC_SECRET",
            org_id=None,
            source="toml_import",
            created_by=None,
        )


def test_toml_env_secret_preserved_when_blank_and_issuer_unchanged(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, engine = env
    _seed_toml_env_secret(env, monkeypatch)
    _login(client)
    response = _save_enabled(client, monkeypatch, client_secret="")
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        current = repo.current_version()
        assert current is not None
        assert current.client_secret_ref == "env:GEORG_TEST_OIDC_SECRET"
        assert current.secrets_ciphertext is None


def test_toml_env_secret_test_connection_blank_issuer_unchanged(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = env
    _seed_toml_env_secret(env, monkeypatch)
    _login(client)
    _patch_idp(monkeypatch, oidc_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/test",
        data={
            "csrf_token": token,
            "issuer_url": ISSUER,
            "client_id": CLIENT_ID,
            "client_secret": "",
        },
    )
    assert response.status_code == 200
    assert "verified" in response.text.lower()


def test_toml_env_secret_issuer_change_refused_on_save(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, engine = env
    _seed_toml_env_secret(env, monkeypatch)
    _login(client)
    response = _save_enabled(
        client, monkeypatch, client_secret="", issuer_url="https://evil.example.org"
    )
    assert response.status_code == 400
    assert "never" in response.text
    with session_factory(engine).begin() as s:
        current = OidcAuthRepository(s).current_version()
        assert current is not None and current.issuer_url == ISSUER


def test_toml_env_secret_issuer_change_refused_on_test_connection(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = env
    _seed_toml_env_secret(env, monkeypatch)
    _login(client)
    _patch_idp(monkeypatch, oidc_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/test",
        data={
            "csrf_token": token,
            "issuer_url": "https://evil.example.org",
            "client_id": CLIENT_ID,
            "client_secret": "",
        },
    )
    assert response.status_code == 200
    assert "never" in response.text
    assert "verified" not in response.text.lower()


def test_toml_env_secret_replaced_by_literal(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _seed_toml_env_secret(env, monkeypatch)
    _login(client)
    response = _save_enabled(client, monkeypatch, client_secret="brand-new-literal-secret")
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        current = repo.current_version()
        assert current is not None
        assert current.client_secret_ref == DB_SECRET_PLACEHOLDER
        assert repo.decrypt_secrets(current.id)["client_secret"] == "brand-new-literal-secret"


def test_disable_refused_without_other_path(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    _strip_passwords(engine)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/disable", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 400
    assert "local password" in response.text
    with session_factory(engine).begin() as s:
        current = OidcAuthRepository(s).current_version()
        assert current is not None and current.enabled


def test_disable_with_inline_password_is_atomic(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    _strip_passwords(engine)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/disable",
        data={"csrf_token": token, "password": "a brand new local password"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        current = OidcAuthRepository(s).current_version()
        assert current is not None and not current.enabled
        root = UserRepository(s).by_username("root")
        assert root is not None and root.password_hash != ""
        actions = [row.action for row in s.scalars(select(AuditLog)).all()]
        assert "oidc_auth.disable" in actions


def test_disable_allowed_with_wordpress_enabled(
    env: Any, monkeypatch: pytest.MonkeyPatch, engine: Engine
) -> None:
    client, _ = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    _strip_passwords(engine)
    with session_factory(engine).begin() as s:
        WordPressAuthRepository(s).save(
            enabled=True,
            site_url="https://www.example.org",
            key_id="k",
            key_ref="env:NOPE",
            source="ui",
        )
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/disable", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        current = OidcAuthRepository(s).current_version()
        assert current is not None and not current.enabled


def test_wordpress_disable_allowed_with_verified_oidc(
    env: Any, monkeypatch: pytest.MonkeyPatch, engine: Engine
) -> None:
    """Symmetric Guard 2: enabled+verified OIDC counts as a remaining sign-in path."""
    client, _ = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        current = repo.current_version()
        assert current is not None
        repo.stamp_worked(current.id)
        UserRepository(s).sync_external(
            f"oidc:{ISSUER}:admin-sub",
            "oidcadmin",
            "admin",
            display_name="OIDC Admin",
            email=None,
        )
        WordPressAuthRepository(s).save(
            enabled=True,
            site_url="https://www.example.org",
            key_id="k",
            key_ref="env:NOPE",
            source="ui",
        )
    _strip_passwords(engine)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/disable", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        current = WordPressAuthRepository(s).current_version()
        assert current is not None and not current.enabled


def test_wordpress_disable_refused_with_unverified_oidc(
    env: Any, monkeypatch: pytest.MonkeyPatch, engine: Engine
) -> None:
    """OIDC enabled but never signed in does not count as a verified remaining path."""
    client, _ = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    with session_factory(engine).begin() as s:
        WordPressAuthRepository(s).save(
            enabled=True,
            site_url="https://www.example.org",
            key_id="k",
            key_ref="env:NOPE",
            source="ui",
        )
    _strip_passwords(engine)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/disable", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 400


def test_restore_enabled_runs_check(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/disable", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        versions = list(OidcAuthRepository(s).versions())
        enabled_version = next(v for v in versions if v.enabled)
    # Restore against a failing IdP is refused.
    _patch_idp(monkeypatch, oidc_handler(token_error="invalid_client"))
    token = _csrf(client)
    response = client.post(
        f"/admin/sign-in/oidc/restore/{enabled_version.id}",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 400
    # Restore against a passing IdP succeeds.
    _patch_idp(monkeypatch, oidc_handler())
    token = _csrf(client)
    response = client.post(
        f"/admin/sign-in/oidc/restore/{enabled_version.id}",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        current = OidcAuthRepository(s).current_version()
        assert current is not None and current.enabled
        assert current.source == "restore"
        actions = [row.action for row in s.scalars(select(AuditLog)).all()]
        assert "oidc_auth.restore" in actions


def test_restore_disabled_version_guarded(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    token = _csrf(client)
    client.post("/admin/sign-in/oidc/disable", data={"csrf_token": token}, follow_redirects=False)
    # Re-enable (second enabled version becomes current).
    assert _save_enabled(client, monkeypatch, client_secret="").status_code == 303
    with session_factory(engine).begin() as s:
        versions = list(OidcAuthRepository(s).versions())
        disabled_version = next(v for v in versions if not v.enabled)
    _strip_passwords(engine)
    token = _csrf(client)
    response = client.post(
        f"/admin/sign-in/oidc/restore/{disabled_version.id}",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "sign-in path" in response.text
    with session_factory(engine).begin() as s:
        current = OidcAuthRepository(s).current_version()
        assert current is not None and current.enabled


def test_oidc_history_table(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    page = client.get("/admin/sign-in")
    assert "OIDC history" in page.text
    assert "v1" in page.text
    assert CLIENT_SECRET not in page.text


def test_test_connection_endpoint(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = env
    _login(client)
    _patch_idp(monkeypatch, oidc_handler())
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/test",
        data=_oidc_form(token),
    )
    assert response.status_code == 200
    assert "OK" in response.text
    assert CLIENT_SECRET not in response.text


def test_test_connection_redacts_secret(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, engine = env
    _login(client)
    _patch_idp(monkeypatch, oidc_handler(timeout=True))
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/test",
        data=_oidc_form(token),
    )
    assert response.status_code == 200
    assert CLIENT_SECRET not in response.text
    with session_factory(engine).begin() as s:
        rows = [row for row in s.scalars(select(AuditLog)).all() if row.action == "oidc_auth.check"]
        assert rows
        for row in rows:
            assert CLIENT_SECRET not in str(row.detail)


def test_wordpress_disable_refused_with_reviewer_only_oidc(
    env: Any, monkeypatch: pytest.MonkeyPatch, engine: Engine
) -> None:
    """A verified OIDC sign-in without any OIDC-linked admin is not an admin fallback."""
    client, _ = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    with session_factory(engine).begin() as s:
        repo = OidcAuthRepository(s)
        current = repo.current_version()
        assert current is not None
        repo.stamp_worked(current.id)
        UserRepository(s).sync_external(
            f"oidc:{ISSUER}:rev-sub",
            "oidcrev",
            "reviewer",
            display_name="OIDC Reviewer",
            email=None,
        )
        WordPressAuthRepository(s).save(
            enabled=True,
            site_url="https://www.example.org",
            key_id="k",
            key_ref="env:NOPE",
            source="ui",
        )
    _strip_passwords(engine)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/disable", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 400


def test_disabled_mode_with_enable_checkbox_is_guarded(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selecting Disabled while the enable box stays checked must not bypass Guard 2."""
    client, engine = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    _strip_passwords(engine)
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/save",
        data=_oidc_form(token, oidc_mode="disabled", enabled="true", client_secret=""),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "disable panel" in response.text
    with session_factory(engine).begin() as s:
        current = OidcAuthRepository(s).current_version()
        assert current is not None and current.enabled


def test_trailing_slash_issuer_accepted(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """An issuer published with a trailing slash must pass exact-match verification."""
    client, engine = env
    _login(client)
    _patch_idp(monkeypatch, oidc_handler(issuer=ISSUER + "/"))
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/save",
        data=_oidc_form(token, issuer_url=ISSUER + "/", enabled="true", attest_admin="true"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory(engine).begin() as s:
        current = OidcAuthRepository(s).current_version()
        assert current is not None and current.issuer_url == ISSUER + "/"


def test_blank_secret_not_sent_to_different_issuer(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching providers with a blank secret field refuses to reuse the old secret."""
    client, _ = env
    _login(client)
    assert _save_enabled(client, monkeypatch).status_code == 303
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/save",
        data=_oidc_form(
            token,
            issuer_url="https://other-idp.example.org",
            client_secret="",
            enabled="true",
            attest_admin="true",
        ),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "never sent to a different provider" in response.text
    # The Test connection endpoint applies the same rule.
    token = _csrf(client)
    response = client.post(
        "/admin/sign-in/oidc/test",
        data=_oidc_form(token, issuer_url="https://other-idp.example.org", client_secret=""),
    )
    assert "never sent to a different provider" in response.text


def test_verify_requires_https_end_session() -> None:
    endpoints = {
        "authorization_endpoint": ISSUER + "/authorize",
        "token_endpoint": ISSUER + "/token",
        "jwks_uri": ISSUER + "/jwks",
    }

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    **endpoints,
                    "end_session_endpoint": "http://insecure.example.org/logout",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if path.endswith("/jwks"):
            return httpx.Response(200, json={"keys": [{"kid": "k1", "alg": "RS256", "kty": "RSA"}]})
        if path.endswith("/token"):
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(404)

    result = check(handle)
    assert not result.ok
    assert "end_session_endpoint is not https" in result.message


def test_verify_requires_key_ids() -> None:
    result = check(oidc_handler(jwks_keys=[{"alg": "RS256", "kty": "RSA", "use": "sig"}]))
    assert not result.ok


def test_probe_sends_registered_redirect_uri() -> None:
    seen: list[str] = []

    base_handler = oidc_handler()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            from urllib.parse import parse_qs

            form = {k: v[0] for k, v in parse_qs(request.read().decode()).items()}
            seen.append(form.get("redirect_uri", ""))
        return base_handler(request)

    result = verify_oidc_connection(
        ISSUER,
        CLIENT_ID,
        CLIENT_SECRET,
        redirect_uri="https://georg.example.org/login/oidc/callback",
        client_factory=factory_for(handle),
    )
    assert result.ok
    assert seen == ["https://georg.example.org/login/oidc/callback"]


def test_verify_malformed_endpoint_url_rejected_not_crash() -> None:
    endpoints = {
        "authorization_endpoint": ISSUER + "/authorize",
        "token_endpoint": ISSUER + "/token",
        "jwks_uri": ISSUER + "/jwks",
    }

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    **endpoints,
                    "end_session_endpoint": "https://[::1/logout",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        return httpx.Response(404)

    result = check(handle)
    assert not result.ok
    assert "end_session_endpoint is not a valid URL" in result.message
