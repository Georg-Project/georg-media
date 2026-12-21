# SPDX-License-Identifier: AGPL-3.0-only
"""Offline OIDC Authorization Code + PKCE sign-in tests with a fake in-process IdP."""

import base64
import hashlib
import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, unquote_plus, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient
from jwt.algorithms import ECAlgorithm, RSAAlgorithm
from sqlalchemy import Engine, select

from georg.core.config import GEORG_PLATFORM_OIDC_ISSUER, GeorgConfig
from georg.db.engine import session_factory
from georg.db.models import AuditLog
from georg.db.oidc_auth_store import OidcAuthRepository
from georg.db.repositories import UserRepository
from georg.web import create_app
from georg.web.oidc_auth import OidcError, OidcProtocol, pack_state, unpack_state

ISSUER = "https://id.example.org"
CLIENT_ID = "georg-media-test"
CLIENT_SECRET = "test-client-secret-with-at-least-32-bytes"


def _jwk(key: Any, kid: str, alg: str) -> dict[str, Any]:
    algorithm = RSAAlgorithm if alg == "RS256" else ECAlgorithm
    data = cast(dict[str, Any], algorithm.to_jwk(key.public_key(), as_dict=True))
    data.update({"kid": kid, "alg": alg, "use": "sig"})
    return data


class FakeIdP:
    def __init__(self) -> None:
        self.rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.ec_key = ec.generate_private_key(ec.SECP256R1())
        self.keys = [
            _jwk(self.rsa_key, "rsa-1", "RS256"),
            _jwk(self.ec_key, "ec-1", "ES256"),
        ]
        self.private_keys: dict[str, Any] = {"rsa-1": self.rsa_key, "ec-1": self.ec_key}
        self.active_kid = "rsa-1"
        self.algorithm = "RS256"
        self.nonce = ""
        self.claims: dict[str, Any] = {}
        self.token_posts: list[dict[str, str]] = []
        self.basic_auth_secrets: list[str] = []
        self.jwks_requests = 0
        self.discovery_requests = 0
        self.discovery_issuer = ISSUER
        self.authorization_endpoint = ISSUER + "/authorize"
        self.include_end_session = True
        self.token_auth_methods = ["client_secret_post"]
        self.requires_secret = False
        self.challenge = ""
        self.transport = httpx.MockTransport(self.handle)

    def jwks(self) -> dict[str, Any]:
        return {"keys": [key for key in self.keys if key["kid"] in self.private_keys]}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            self.discovery_requests += 1
            return httpx.Response(
                200,
                json={
                    "issuer": self.discovery_issuer,
                    "authorization_endpoint": self.authorization_endpoint,
                    "token_endpoint": ISSUER + "/token",
                    "jwks_uri": ISSUER + "/jwks",
                    **(
                        {"end_session_endpoint": ISSUER + "/logout"}
                        if self.include_end_session
                        else {}
                    ),
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": self.token_auth_methods,
                },
            )
        if path == "/jwks":
            self.jwks_requests += 1
            return httpx.Response(200, json=self.jwks())
        if path == "/token":
            return self._token(request)
        return httpx.Response(404, json={"error": "not_found"})

    def _token(self, request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs

        form = {k: v[0] for k, v in parse_qs(request.read().decode()).items()}
        authorization = request.headers.get("authorization", "")
        if authorization.startswith("Basic "):
            try:
                decoded = base64.b64decode(authorization.removeprefix("Basic ")).decode()
                _, basic_secret = decoded.split(":", 1)
                basic_secret = unquote_plus(basic_secret)
                self.basic_auth_secrets.append(basic_secret)
                form["client_secret"] = basic_secret
            except (ValueError, UnicodeDecodeError):
                pass
        self.token_posts.append(form)
        expected = (
            base64.urlsafe_b64encode(
                hashlib.sha256(form.get("code_verifier", "").encode()).digest()
            )
            .rstrip(b"=")
            .decode()
        )
        if form.get("code") != "good-code" or expected != self.challenge:
            return httpx.Response(400, json={"error": "invalid_grant"})
        if self.requires_secret and form.get("client_secret") != CLIENT_SECRET:
            return httpx.Response(401, json={"error": "invalid_client"})
        return httpx.Response(200, json={"id_token": self.id_token(), "token_type": "Bearer"})

    def id_token(self, **changes: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": "subject-1",
            "exp": now + 300,
            "iat": now,
            "nbf": now - 5,
            "nonce": self.nonce,
            "georg_role": "admin",
            "org_id": "org-1",
            "name": "Ada Admin",
            "email": "ada@example.org",
            "email_verified": True,
        }
        claims.update(self.claims)
        token_changes = dict(changes)
        kid = cast(str, token_changes.pop("kid", self.active_kid))
        algorithm = cast(str, token_changes.pop("alg", self.algorithm))
        claims.update(token_changes)
        key = self.private_keys[kid]
        return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})

    def rotate(self) -> None:
        old = self.active_kid
        replacement = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.private_keys = {"rsa-2": replacement, "ec-1": self.ec_key}
        self.keys = [_jwk(replacement, "rsa-2", "RS256"), _jwk(self.ec_key, "ec-1", "ES256")]
        self.active_kid = "rsa-2"
        assert old == "rsa-1"


def _config(tmp_path: Path, *, secret: bool = True) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path / "data",
        "inputs": [{"name": "drive", "type": "local_folder", "options": {"root": tmp_path}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "oidc_auth": {
            "enabled": True,
            "provider": "custom",
            "issuer_url": ISSUER,
            "client_id": CLIENT_ID,
            "client_secret": "env:OIDC_TEST_SECRET" if secret else None,
            "org_id": "org-1",
        },
    })  # fmt: skip


@pytest.fixture
def fake() -> FakeIdP:
    return FakeIdP()


@pytest.fixture
def client(
    engine: Engine, tmp_path: Path, fake: FakeIdP, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setenv("OIDC_TEST_SECRET", CLIENT_SECRET)
    fake.requires_secret = True
    app = create_app(
        _config(tmp_path), engine, secret_key="test-secret", oidc_transport=fake.transport
    )
    with TestClient(app) as test_client:
        yield test_client


def _start(client: TestClient, fake: FakeIdP) -> tuple[str, str]:
    response = client.get("/login/oidc?next=/services", follow_redirects=False)
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith(ISSUER + "/authorize?")
    query = parse_qs(urlsplit(location).query)
    state = query["state"][0]
    fake.nonce = query["nonce"][0]
    fake.challenge = query["code_challenge"][0]
    assert query["code_challenge_method"] == ["S256"]
    assert query["scope"] == ["openid profile email"]
    return state, location


def _callback(client: TestClient, state: str, *, code: str = "good-code") -> httpx.Response:
    return client.get(f"/login/oidc/callback?code={code}&state={state}", follow_redirects=False)


def _complete(client: TestClient, fake: FakeIdP) -> httpx.Response:
    state, _ = _start(client, fake)
    return _callback(client, state)


def test_discovery_requires_exact_issuer_and_caches_document(fake: FakeIdP) -> None:
    protocol = OidcProtocol(fake.transport)
    first = protocol.discovery(ISSUER)
    assert protocol.discovery(ISSUER) == first
    assert fake.discovery_requests == 1

    fake.discovery_issuer = ISSUER + "/"
    other = OidcProtocol(fake.transport)
    with pytest.raises(OidcError, match="does not exactly match"):
        other.discovery(ISSUER)

    fake.discovery_issuer = ISSUER
    fake.authorization_endpoint = "http://id.example.org/authorize"
    insecure = OidcProtocol(fake.transport)
    with pytest.raises(OidcError, match="must use https"):
        insecure.discovery(ISSUER)


def test_happy_path_confidential_client(client: TestClient, fake: FakeIdP, engine: Engine) -> None:
    response = _complete(client, fake)
    assert response.status_code == 303
    assert response.headers["location"] == "/services"
    assert client.get("/", follow_redirects=False).status_code == 200
    assert fake.token_posts[-1]["client_secret"] == CLIENT_SECRET
    assert len(fake.token_posts[-1]["code_verifier"]) >= 43
    with session_factory(engine).begin() as session:
        user = UserRepository(session).by_external_id(f"oidc:{ISSUER}:subject-1")
        assert user is not None
        assert user.role == "admin"
        assert user.email == "ada@example.org"
        version = OidcAuthRepository(session).current_version()
        assert version is not None and version.last_worked_at is not None
        audit = session.scalar(
            # newest first is not needed in the tiny test database
            select(AuditLog).where(AuditLog.action == "auth.oidc_sign_in")
        )
        assert audit is not None
        rendered = json.dumps(audit.detail)
        assert CLIENT_SECRET not in rendered
        assert "id_token" not in rendered
    cookie = client.cookies.get("georg_session")
    assert cookie is not None
    from base64 import b64decode

    from itsdangerous import TimestampSigner

    session_data = TimestampSigner("test-secret").unsign(cookie)
    rendered_session = b64decode(session_data).decode()
    assert CLIENT_SECRET not in rendered_session
    assert "id_token" not in rendered_session


def test_happy_path_public_pkce_client(
    engine: Engine, tmp_path: Path, fake: FakeIdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.requires_secret = False
    app = create_app(
        _config(tmp_path, secret=False),
        engine,
        secret_key="test-secret",
        oidc_transport=fake.transport,
    )
    with TestClient(app) as test_client:
        assert _complete(test_client, fake).status_code == 303
    assert "client_secret" not in fake.token_posts[-1]


def test_login_page_offers_oidc_and_local_password(client: TestClient) -> None:
    page = client.get("/login")
    assert page.status_code == 200
    assert "Sign in with SSO" in page.text
    assert "Use a local password" in page.text
    assert 'href="/login/oidc?next=/"' in page.text
    assert "next=None" not in page.text


def test_georg_label_uses_georg_platform_copy(
    engine: Engine, tmp_path: Path, fake: FakeIdP
) -> None:
    assert GEORG_PLATFORM_OIDC_ISSUER == "https://id.georg.church"
    data = _config(tmp_path).model_dump(mode="json")
    data["oidc_auth"]["provider"] = "georg"
    app = create_app(
        GeorgConfig.model_validate(data),
        engine,
        secret_key="test-secret",
        oidc_transport=fake.transport,
    )
    with TestClient(app) as test_client:
        assert "Sign in with Georg" in test_client.get("/login").text


def test_state_mismatch_rejected(client: TestClient, fake: FakeIdP) -> None:
    _start(client, fake)
    response = _callback(client, "wrong-state")
    assert response.status_code == 400
    assert client.get("/", follow_redirects=False).status_code == 303


def test_state_replay_rejected(client: TestClient, fake: FakeIdP) -> None:
    state, _ = _start(client, fake)
    assert _callback(client, state).status_code == 303
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/").text)
    assert csrf
    client.post("/logout", data={"csrf_token": csrf.group(1)})
    assert _callback(client, state).status_code == 400


def test_state_expiry_rejected(
    client: TestClient, fake: FakeIdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, _ = _start(client, fake)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 601)
    assert _callback(client, state).status_code == 400


def test_nonce_mismatch_rejected(client: TestClient, fake: FakeIdP) -> None:
    state, _ = _start(client, fake)
    fake.nonce = "different-nonce"
    assert _callback(client, state).status_code == 400


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"iss": "https://evil.example.org"}, "invalid"),
        ({"aud": "other-client"}, "invalid"),
        ({"georg_role": "owner"}, "no Georg role"),
        ({"georg_role": None}, "no Georg role"),
        ({"org_id": "other-org"}, "different organization"),
        ({"org_id": None}, "different organization"),
    ],
)
def test_token_claim_failures_rejected(
    client: TestClient, fake: FakeIdP, changes: dict[str, Any], match: str
) -> None:
    state, _ = _start(client, fake)
    fake.claims = changes
    response = _callback(client, state)
    assert response.status_code in {400, 403}
    assert match in response.text


def test_algorithm_confusion_rejected(client: TestClient, fake: FakeIdP) -> None:
    protocol = OidcProtocol(fake.transport)
    document = protocol.discovery(ISSUER)
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "subject-1",
        "exp": now + 300,
        "iat": now,
        "nonce": "n",
    }
    hs = jwt.encode(claims, CLIENT_SECRET, algorithm="HS256", headers={"kid": "rsa-1"})
    with pytest.raises(OidcError, match="forbidden signing algorithm"):
        protocol.validate_id_token(
            document, hs, issuer_url=ISSUER, client_id=CLIENT_ID, nonce="n", org_id=None
        )
    none_token = jwt.encode(claims, None, algorithm="none", headers={"kid": "rsa-1"})
    with pytest.raises(OidcError, match="forbidden signing algorithm"):
        protocol.validate_id_token(
            document, none_token, issuer_url=ISSUER, client_id=CLIENT_ID, nonce="n", org_id=None
        )


def test_wrong_kid_rejected_after_one_refresh(fake: FakeIdP) -> None:
    protocol = OidcProtocol(fake.transport)
    document = protocol.discovery(ISSUER)
    unknown = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": "subject-1",
            "exp": now + 300,
            "iat": now,
            "nonce": "n",
            "georg_role": "viewer",
        },
        unknown,
        algorithm="RS256",
        headers={"kid": "unknown"},
    )
    before = fake.jwks_requests
    with pytest.raises(OidcError, match="key is unknown"):
        protocol.validate_id_token(
            document, token, issuer_url=ISSUER, client_id=CLIENT_ID, nonce="n", org_id=None
        )
    assert fake.jwks_requests == before + 2


def test_expired_token_leeway_boundary(fake: FakeIdP, monkeypatch: pytest.MonkeyPatch) -> None:
    protocol = OidcProtocol(fake.transport)
    document = protocol.discovery(ISSUER)
    now = int(time.time())
    base = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "subject-1",
        "iat": now - 400,
        "nonce": "n",
        "georg_role": "viewer",
    }
    within = jwt.encode(
        {**base, "exp": now - 59}, fake.rsa_key, algorithm="RS256", headers={"kid": "rsa-1"}
    )
    monkeypatch.setattr(time, "time", lambda: now)
    identity = protocol.validate_id_token(
        document, within, issuer_url=ISSUER, client_id=CLIENT_ID, nonce="n", org_id=None
    )
    assert identity.role == "viewer"
    beyond = jwt.encode(
        {**base, "exp": now - 61}, fake.rsa_key, algorithm="RS256", headers={"kid": "rsa-1"}
    )
    with pytest.raises(OidcError, match="invalid"):
        protocol.validate_id_token(
            document, beyond, issuer_url=ISSUER, client_id=CLIENT_ID, nonce="n", org_id=None
        )


def test_jwks_cache_and_rotation_refresh(fake: FakeIdP) -> None:
    protocol = OidcProtocol(fake.transport)
    document = protocol.discovery(ISSUER)
    fake.nonce = "n"
    first = fake.id_token(georg_role="viewer")
    protocol.validate_id_token(
        document, first, issuer_url=ISSUER, client_id=CLIENT_ID, nonce="n", org_id=None
    )
    cached_requests = fake.jwks_requests
    second = fake.id_token(georg_role="viewer")
    protocol.validate_id_token(
        document, second, issuer_url=ISSUER, client_id=CLIENT_ID, nonce="n", org_id=None
    )
    assert fake.jwks_requests == cached_requests
    fake.rotate()
    rotated = fake.id_token(georg_role="viewer")
    identity = protocol.validate_id_token(
        document, rotated, issuer_url=ISSUER, client_id=CLIENT_ID, nonce="n", org_id=None
    )
    assert identity.role == "viewer"
    assert fake.jwks_requests == cached_requests + 1


def test_es256_token_accepted(fake: FakeIdP) -> None:
    protocol = OidcProtocol(fake.transport)
    document = protocol.discovery(ISSUER)
    token = fake.id_token(kid="ec-1", alg="ES256", georg_role="reviewer")
    identity = protocol.validate_id_token(
        document, token, issuer_url=ISSUER, client_id=CLIENT_ID, nonce=fake.nonce, org_id="org-1"
    )
    assert identity.role == "reviewer"


def test_oidc_session_expires_after_twelve_hours(
    client: TestClient, fake: FakeIdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _complete(client, fake).status_code == 303
    import georg.web.app as web_app

    real = time.time
    monkeypatch.setattr(web_app.time, "time", lambda: real() + 12 * 60 * 60 + 1)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_rp_initiated_logout_redirects_and_fallback(
    client: TestClient, fake: FakeIdP, engine: Engine, tmp_path: Path
) -> None:
    assert _complete(client, fake).status_code == 303
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/").text)
    assert csrf
    response = client.post("/logout", data={"csrf_token": csrf.group(1)}, follow_redirects=False)
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith(ISSUER + "/logout?")
    query = parse_qs(urlsplit(location).query)
    assert query["client_id"] == [CLIENT_ID]
    assert query["post_logout_redirect_uri"] == ["http://testserver/login"]
    assert "id_token_hint" not in query

    fallback_fake = FakeIdP()
    fallback_fake.include_end_session = False
    app = create_app(
        _config(tmp_path / "fallback"),
        engine,
        secret_key="test-secret",
        oidc_transport=fallback_fake.transport,
    )
    with TestClient(app) as other:
        assert _complete(other, fallback_fake).status_code == 303
        token = re.search(r'name="csrf_token" value="([^"]+)"', other.get("/").text)
        assert token
        response = other.post("/logout", data={"csrf_token": token.group(1)})
        assert response.status_code == 200


def test_dynamic_csp_includes_oidc_origins_and_reloads(client: TestClient, engine: Engine) -> None:
    response = client.get("/healthz")
    csp = response.headers["content-security-policy"]
    assert "form-action 'self' https://id.example.org" in csp
    with session_factory(engine).begin() as session:
        repo = OidcAuthRepository(session)
        current = repo.current_version()
        assert current is not None
        repo.save(
            enabled=False,
            provider=current.provider,
            issuer_url=current.issuer_url,
            client_id=current.client_id,
            client_secret_ref=current.client_secret_ref,
            org_id=current.org_id,
        )
    response = client.get("/healthz")
    assert "https://id.example.org" not in response.headers["content-security-policy"]


def test_org_change_ends_existing_oidc_sessions(
    client: TestClient, fake: FakeIdP, engine: Engine
) -> None:
    assert _complete(client, fake).status_code == 303
    assert client.get("/", follow_redirects=False).status_code != 303
    with session_factory(engine).begin() as session:
        repo = OidcAuthRepository(session)
        current = repo.current_version()
        assert current is not None
        repo.save(
            enabled=True,
            provider=current.provider,
            issuer_url=current.issuer_url,
            client_id=current.client_id,
            client_secret_ref=current.client_secret_ref,
            org_id="org-2",
            source="ui",
        )
    # The session was established under org-1; the org-2 configuration ends it.
    assert client.get("/", follow_redirects=False).status_code == 303


def test_state_cookie_signing_roundtrip() -> None:
    from georg.web.oidc_auth import OidcState

    value = OidcState("state", "nonce", "v" * 43, 7, "/services")
    assert unpack_state("secret", pack_state("secret", value)) == value
    with pytest.raises(OidcError):
        unpack_state("other-secret", pack_state("secret", value))


def _oidc_toml(tmp_path: Path) -> Path:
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
        "[oidc_auth]\n"
        "enabled = true\n"
        'provider = "custom"\n'
        f'issuer_url = "{ISSUER}"\n'
        f'client_id = "{CLIENT_ID}"\n'
        'client_secret = "env:OIDC_TEST_SECRET"\n'
        'org_id = "org-1"\n'
    )
    return path


def test_cli_disable_oidc_takes_effect_live_and_status_hides_secrets(
    tmp_path: Path,
    fake: FakeIdP,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from georg.cli import main
    from georg.core.config import load_config
    from georg.db import create_engine, upgrade
    from georg.db.engine import database_path
    from georg.db.models import AuditLog

    monkeypatch.setenv("OIDC_TEST_SECRET", CLIENT_SECRET)
    config_path = _oidc_toml(tmp_path)
    monkeypatch.setenv("GEORG_CONFIG", str(config_path))
    config = load_config(config_path)
    db_path = database_path(config.data_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    upgrade(db_path)
    engine = create_engine(db_path)
    try:
        app = create_app(config, engine, secret_key="test-secret", oidc_transport=fake.transport)
        with TestClient(app) as test_client:
            response = test_client.get("/healthz")
            assert response.status_code == 200
            assert "https://id.example.org" in response.headers["content-security-policy"]

            assert main(["auth", "status"]) == 0
            status_out = capsys.readouterr().out
            assert "wordpress sign-in: disabled" in status_out
            assert "oidc sign-in: enabled" in status_out
            assert "provider: custom" in status_out
            assert f"issuer: {ISSUER}" in status_out
            assert f"client_id: {CLIENT_ID}" in status_out
            assert "org_id: org-1" in status_out
            assert "oidc version: 1" in status_out
            assert "oidc last_worked_at: never" in status_out
            assert "local password-capable admins: 0" in status_out
            assert CLIENT_SECRET not in status_out

            assert main(["auth", "disable-oidc"]) == 0
            captured = capsys.readouterr()
            assert "OIDC sign-in disabled (version 2)" in captured.out
            assert "no other working sign-in path" in captured.err
            assert "georg user add <username> --role admin" in captured.err
            assert CLIENT_SECRET not in captured.out + captured.err

            response = test_client.get("/healthz")
            assert "https://id.example.org" not in response.headers["content-security-policy"]

        with session_factory(engine).begin() as session:
            current = OidcAuthRepository(session).current_version()
            assert current is not None and not current.enabled and current.source == "cli"
            audits = list(session.query(AuditLog).filter_by(action="oidc_auth.disable"))
            assert len(audits) == 1
            assert audits[0].detail["via"] == "cli"
            assert CLIENT_SECRET not in repr(audits[0].detail)
    finally:
        engine.dispose()


def test_last_worked_at_is_stamped_on_the_initiating_version(
    client: TestClient, fake: FakeIdP, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from georg.web.oidc_auth import OidcProtocol

    state, _ = _start(client, fake)
    sessions = session_factory(engine)
    with sessions() as session:
        first = OidcAuthRepository(session).current_version()
        assert first is not None
        first_id = first.id
    real_validate = OidcProtocol.validate_id_token

    def validate_and_change_config(self: OidcProtocol, *args: Any, **kwargs: Any) -> Any:
        identity = real_validate(self, *args, **kwargs)
        with sessions.begin() as session:
            repo = OidcAuthRepository(session)
            current = repo.current_version()
            assert current is not None and current.id == first_id
            repo.save(
                enabled=True,
                provider=current.provider,
                issuer_url=current.issuer_url,
                client_id=current.client_id,
                client_secret_ref=current.client_secret_ref,
                org_id=current.org_id,
            )
        return identity

    monkeypatch.setattr(OidcProtocol, "validate_id_token", validate_and_change_config)
    assert _callback(client, state).status_code == 303
    with sessions() as session:
        repo = OidcAuthRepository(session)
        assert repo.get_version(first_id).last_worked_at is not None
        current = repo.current_version()
        assert current is not None and current.id != first_id
        assert current.last_worked_at is None


def test_oidc_wordpress_and_local_password_coexist(
    engine: Engine, tmp_path: Path, fake: FakeIdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    from georg.web.auth import hash_password

    monkeypatch.setenv("OIDC_TEST_SECRET", CLIENT_SECRET)
    data = _config(tmp_path).model_dump(mode="json")
    data["wordpress_auth"] = {
        "enabled": True,
        "site_url": "https://www.example.org",
        "key_id": "wp-key",
        "key": base64.urlsafe_b64encode(b"w" * 32).rstrip(b"=").decode(),
        "allow_insecure_http": True,
    }
    config = GeorgConfig.model_validate(data)
    fake.include_end_session = False
    with session_factory(engine).begin() as session:
        UserRepository(session).add("local-admin", hash_password("local-password"), "admin")
    app = create_app(config, engine, secret_key="test-secret", oidc_transport=fake.transport)
    with TestClient(app) as test_client:
        page = test_client.get("/login")
        assert page.status_code == 200
        assert "Sign in with SSO" in page.text
        assert "Sign in with WordPress" in page.text
        assert "Use a local password" in page.text
        csp = page.headers["content-security-policy"]
        assert "https://id.example.org" in csp
        assert "https://www.example.org" in csp

        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
        assert csrf
        response = test_client.post(
            "/login",
            data={
                "csrf_token": csrf.group(1),
                "username": "local-admin",
                "password": "local-password",
                "next": "/",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert test_client.get("/", follow_redirects=False).status_code == 200

        assert _complete(test_client, fake).status_code == 303
        home = test_client.get("/", follow_redirects=False)
        assert home.status_code == 200
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', home.text)
        assert csrf
        logout = test_client.post(
            "/logout", data={"csrf_token": csrf.group(1)}, follow_redirects=False
        )
        assert logout.status_code == 200
        assert "wp-login.php" not in logout.text


def test_existing_oidc_session_keeps_role_until_relogin(
    client: TestClient, fake: FakeIdP, engine: Engine
) -> None:
    assert _complete(client, fake).status_code == 303
    with session_factory(engine).begin() as session:
        user = UserRepository(session).by_external_id(f"oidc:{ISSUER}:subject-1")
        assert user is not None
        UserRepository(session).set_role(user.id, "viewer")
    assert client.get("/admin/sign-in", follow_redirects=False).status_code == 200


def test_confidential_client_uses_basic_auth_by_default(
    engine: Engine, tmp_path: Path, fake: FakeIdP, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OIDC_TEST_SECRET", CLIENT_SECRET)
    fake.requires_secret = True
    fake.token_auth_methods = []
    app = create_app(
        _config(tmp_path), engine, secret_key="test-secret", oidc_transport=fake.transport
    )
    with TestClient(app) as test_client:
        assert _complete(test_client, fake).status_code == 303
    assert fake.basic_auth_secrets[-1] == CLIENT_SECRET
    assert fake.token_posts[-1]["client_secret"] == CLIENT_SECRET


def test_custom_provider_accepts_only_fixed_georg_role_claim(fake: FakeIdP) -> None:
    protocol = OidcProtocol(fake.transport)
    document = protocol.discovery(ISSUER)
    token = fake.id_token(georg_role=None, org_role="admin")
    with pytest.raises(OidcError, match="no Georg role"):
        protocol.validate_id_token(
            document,
            token,
            issuer_url=ISSUER,
            client_id=CLIENT_ID,
            nonce=fake.nonce,
            org_id="org-1",
            provider="custom",
        )
    identity = protocol.validate_id_token(
        document,
        token,
        issuer_url=ISSUER,
        client_id=CLIENT_ID,
        nonce=fake.nonce,
        org_id="org-1",
        provider="georg",
    )
    assert identity.role == "admin"


def test_oidc_linking_preserves_local_password_fallback(
    client: TestClient, fake: FakeIdP, engine: Engine
) -> None:
    from georg.web.auth import hash_password, verify_password

    with session_factory(engine).begin() as session:
        UserRepository(session).add(
            "ada-local", hash_password("local-password"), "admin", email="ada@example.org"
        )
    assert _complete(client, fake).status_code == 303
    with session_factory(engine).begin() as session:
        user = UserRepository(session).by_external_id(f"oidc:{ISSUER}:subject-1")
        assert user is not None
        assert user.username == "ada-local"
        assert verify_password(user.password_hash, "local-password")


def test_unverified_oidc_email_does_not_link_local_account(
    client: TestClient, fake: FakeIdP, engine: Engine
) -> None:
    from georg.web.auth import hash_password

    fake.claims = {"email_verified": False}
    with session_factory(engine).begin() as session:
        UserRepository(session).add(
            "ada-local", hash_password("local-password"), "admin", email="ada@example.org"
        )
    assert _complete(client, fake).status_code == 303
    with session_factory(engine).begin() as session:
        repo = UserRepository(session)
        local = repo.by_username("ada-local")
        linked = repo.by_external_id(f"oidc:{ISSUER}:subject-1")
        assert local is not None and local.external_id is None
        assert linked is not None and linked.id != local.id


def test_single_entry_audience_array_accepted(fake: FakeIdP) -> None:
    protocol = OidcProtocol(fake.transport)
    document = protocol.discovery(ISSUER)
    token = fake.id_token(aud=[CLIENT_ID])
    identity = protocol.validate_id_token(
        document,
        token,
        issuer_url=ISSUER,
        client_id=CLIENT_ID,
        nonce=fake.nonce,
        org_id="org-1",
    )
    assert identity.subject == "subject-1"

    multi = fake.id_token(aud=[CLIENT_ID, "other-client"])
    with pytest.raises(OidcError, match="audience does not exactly match"):
        protocol.validate_id_token(
            document,
            multi,
            issuer_url=ISSUER,
            client_id=CLIENT_ID,
            nonce=fake.nonce,
            org_id="org-1",
        )


def test_cli_disable_oidc_works_when_saved_georg_config_is_invalid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from georg.cli import main
    from georg.core.config import load_config
    from georg.db import create_engine, upgrade
    from georg.db.engine import database_path

    monkeypatch.setenv("OIDC_TEST_SECRET", CLIENT_SECRET)
    config_path = _oidc_toml(tmp_path)
    monkeypatch.setenv("GEORG_CONFIG", str(config_path))
    config = load_config(config_path)
    db_path = database_path(config.data_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    upgrade(db_path)
    engine = create_engine(db_path)
    try:
        assert main(["auth", "status"]) == 0
        capsys.readouterr()
        with session_factory(engine).begin() as session:
            repo = OidcAuthRepository(session)
            current = repo.current_version()
            assert current is not None
            repo.save(
                enabled=True,
                provider="georg",
                issuer_url=GEORG_PLATFORM_OIDC_ISSUER,
                client_id=CLIENT_ID,
                client_secret_ref=current.client_secret_ref,
                org_id=None,
                source="ui",
            )
        assert main(["auth", "status"]) == 0
        assert main(["auth", "disable-oidc"]) == 0
        with session_factory(engine).begin() as session:
            current = OidcAuthRepository(session).current_version()
            assert current is not None and not current.enabled
    finally:
        engine.dispose()


def test_georg_namespaced_claims_use_canonical_domain(fake: FakeIdP) -> None:
    protocol = OidcProtocol(fake.transport)
    document = protocol.discovery(ISSUER)
    token = fake.id_token(
        georg_role=None,
        org_id=None,
        **{
            "https://georg.church/claims/org_role": "reviewer",
            "https://georg.church/claims/org_id": "org-1",
        },
    )
    identity = protocol.validate_id_token(
        document,
        token,
        issuer_url=ISSUER,
        client_id=CLIENT_ID,
        nonce=fake.nonce,
        org_id="org-1",
        provider="georg",
    )
    assert identity.role == "reviewer"
    assert identity.org_id == "org-1"
