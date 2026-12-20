# SPDX-License-Identifier: AGPL-3.0-only
"""OIDC Authorization Code + PKCE verification and protocol helpers."""

import base64
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from typing import Any, Final, cast
from urllib.parse import quote_plus, urlencode, urlsplit

import httpx
import jwt
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

OIDC_STATE_COOKIE: Final = "georg_oidc_state"
OIDC_AUTH_METHOD_KEY: Final = "auth_method"
OIDC_SESSION_METHOD: Final = "oidc"
OIDC_SESSION_EXPIRES_AT: Final = "oidc_expires_at"
OIDC_SESSION_DISPLAY_NAME: Final = "oidc_display_name"
OIDC_SESSION_ISSUER: Final = "oidc_issuer"
OIDC_SESSION_ORG: Final = "oidc_org"
OIDC_SESSION_SUBJECT: Final = "oidc_subject"
OIDC_SESSION_TTL_SECONDS: Final = 12 * 60 * 60
OIDC_STATE_TTL_SECONDS: Final = 10 * 60
JWKS_TTL_SECONDS: Final = 15 * 60
DISCOVERY_TTL_SECONDS: Final = 15 * 60
ALLOWED_ALGORITHMS: Final = ("RS256", "ES256")
GEORG_ROLE_CLAIMS: Final = ("org_role", "https://georg.church/claims/org_role", "georg_role")
CUSTOM_ROLE_CLAIMS: Final = ("georg_role",)
ORG_CLAIMS: Final = ("org_id", "https://georg.church/claims/org_id")
ACCEPTED_ROLES: Final = frozenset({"admin", "reviewer", "viewer"})


class OidcError(ValueError):
    """An OIDC endpoint, token, or identity claim failed validation."""


@dataclass(frozen=True)
class DiscoveryDocument:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    end_session_endpoint: str | None = None
    token_endpoint_auth_methods: tuple[str, ...] = ()


@dataclass(frozen=True)
class OidcIdentity:
    subject: str
    role: str
    display_name: str
    email: str | None
    email_verified: bool
    username: str
    external_id: str
    org_id: str | None


@dataclass(frozen=True)
class OidcState:
    state: str
    nonce: str
    code_verifier: str
    version_id: int | None
    next: str


def new_pkce_verifier() -> str:
    """A fresh RFC 7636 verifier (86 characters, above the 43-character minimum)."""
    return secrets.token_urlsafe(64)


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _serializer(secret_key: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret_key, salt="georg-oidc-state-v1")


def pack_state(secret_key: str, value: OidcState) -> str:
    return _serializer(secret_key).dumps(
        {
            "state": value.state,
            "nonce": value.nonce,
            "code_verifier": value.code_verifier,
            "version_id": value.version_id,
            "next": value.next,
        }
    )


def unpack_state(secret_key: str, packed: str) -> OidcState:
    try:
        raw = cast(
            dict[str, Any],
            _serializer(secret_key).loads(packed, max_age=OIDC_STATE_TTL_SECONDS),
        )
    except SignatureExpired:
        raise OidcError("Sign-in attempt expired; try again.") from None
    except BadSignature:
        raise OidcError("Sign-in attempt is invalid; try again.") from None
    state = raw.get("state")
    nonce = raw.get("nonce")
    verifier = raw.get("code_verifier")
    version_id = raw.get("version_id")
    next_path = raw.get("next")
    if (
        not isinstance(state, str)
        or not isinstance(nonce, str)
        or not isinstance(verifier, str)
        or len(verifier) < 43
        or not isinstance(next_path, str)
        or (version_id is not None and not isinstance(version_id, int))
    ):
        raise OidcError("Sign-in attempt is invalid; try again.")
    return OidcState(state, nonce, verifier, version_id, next_path)


class OidcProtocol:
    """Discovery, token exchange, cached JWKS lookup, and offline ID-token validation."""

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self.transport = transport
        self._discovery: dict[str, tuple[float, DiscoveryDocument]] = {}
        self._jwks: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def _get_json(self, url: str) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=5.0, transport=self.transport) as client:
                response = client.get(url)
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OidcError("OIDC provider is unreachable or returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise OidcError("OIDC provider returned invalid JSON")
        return cast(dict[str, Any], data)

    def discovery(self, issuer_url: str) -> DiscoveryDocument:
        now = time.monotonic()
        cached = self._discovery.get(issuer_url)
        if cached is not None and now - cached[0] < DISCOVERY_TTL_SECONDS:
            return cached[1]
        url = issuer_url.rstrip("/") + "/.well-known/openid-configuration"
        data = self._get_json(url)
        if data.get("issuer") != issuer_url:
            raise OidcError("OIDC discovery issuer does not exactly match the configured issuer")
        authorization = data.get("authorization_endpoint")
        token = data.get("token_endpoint")
        jwks_uri = data.get("jwks_uri")
        if not all(isinstance(v, str) and v for v in (authorization, token, jwks_uri)):
            raise OidcError("OIDC discovery document is incomplete")
        end_session = data.get("end_session_endpoint")
        endpoints = [authorization, token, jwks_uri]
        if isinstance(end_session, str):
            endpoints.append(end_session)
        if any(urlsplit(cast(str, endpoint)).scheme != "https" for endpoint in endpoints):
            raise OidcError("OIDC endpoints must use https")
        auth_methods = data.get("token_endpoint_auth_methods_supported")
        document = DiscoveryDocument(
            issuer=cast(str, data["issuer"]),
            authorization_endpoint=cast(str, authorization),
            token_endpoint=cast(str, token),
            jwks_uri=cast(str, jwks_uri),
            end_session_endpoint=end_session if isinstance(end_session, str) else None,
            token_endpoint_auth_methods=tuple(
                method for method in auth_methods if isinstance(method, str)
            )
            if isinstance(auth_methods, list)
            else (),
        )
        self._discovery[issuer_url] = (now, document)
        return document

    def authorization_url(
        self,
        document: DiscoveryDocument,
        *,
        client_id: str,
        redirect_uri: str,
        state: str,
        nonce: str,
        verifier: str,
    ) -> str:
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": "openid profile email",
                "state": state,
                "nonce": nonce,
                "code_challenge": pkce_challenge(verifier),
                "code_challenge_method": "S256",
            }
        )
        return (
            document.authorization_endpoint
            + ("&" if "?" in document.authorization_endpoint else "?")
            + query
        )

    def exchange_code(
        self,
        document: DiscoveryDocument,
        *,
        client_id: str,
        client_secret: str | None,
        redirect_uri: str,
        code: str,
        verifier: str,
    ) -> dict[str, Any]:
        form = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code": code,
            "code_verifier": verifier,
        }
        auth_methods = document.token_endpoint_auth_methods
        if (
            client_secret is not None
            and auth_methods
            and "client_secret_basic" not in auth_methods
            and "client_secret_post" not in auth_methods
        ):
            raise OidcError("OIDC provider supports no compatible client authentication method")
        use_post_secret = (
            client_secret is not None
            and "client_secret_post" in auth_methods
            and "client_secret_basic" not in auth_methods
        )
        if use_post_secret:
            form["client_secret"] = cast(str, client_secret)
        try:
            with httpx.Client(timeout=5.0, transport=self.transport) as client:
                headers = {"accept": "application/json"}
                if client_secret is not None and not use_post_secret:
                    credentials = (
                        quote_plus(client_id, safe="") + ":" + quote_plus(client_secret, safe="")
                    )
                    encoded = base64.b64encode(credentials.encode()).decode()
                    headers["authorization"] = f"Basic {encoded}"
                response = client.post(
                    document.token_endpoint,
                    data=form,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            raise OidcError("OIDC token endpoint is unreachable") from exc
        try:
            data = response.json()
        except ValueError as exc:
            raise OidcError("OIDC token endpoint returned invalid JSON") from exc
        if response.status_code != 200 or not isinstance(data, dict):
            error = data.get("error") if isinstance(data, dict) else None
            raise OidcError(f"OIDC token exchange failed ({error or response.status_code})")
        return cast(dict[str, Any], data)

    def _jwks_keys(self, jwks_uri: str, *, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        cached = self._jwks.get(jwks_uri)
        if cached is not None and not force and now - cached[0] < JWKS_TTL_SECONDS:
            return cached[1]
        data = self._get_json(jwks_uri)
        keys = data.get("keys")
        if not isinstance(keys, list):
            raise OidcError("OIDC JWKS document is invalid")
        clean = [cast(dict[str, Any], key) for key in keys if isinstance(key, dict)]
        self._jwks[jwks_uri] = (now, clean)
        return clean

    def _signing_key(self, jwks_uri: str, token: str) -> Any:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as exc:
            raise OidcError("OIDC ID token is malformed") from exc
        algorithm = header.get("alg")
        kid = header.get("kid")
        if algorithm not in ALLOWED_ALGORITHMS:
            raise OidcError("OIDC ID token uses a forbidden signing algorithm")
        if not isinstance(kid, str) or not kid:
            raise OidcError("OIDC ID token has no key id")
        keys = self._jwks_keys(jwks_uri)
        matches = [key for key in keys if key.get("kid") == kid]
        if not matches:
            matches = [
                key for key in self._jwks_keys(jwks_uri, force=True) if key.get("kid") == kid
            ]
        if not matches:
            raise OidcError("OIDC ID token key is unknown")
        try:
            return jwt.PyJWK(cast(Any, matches[0]), algorithm=cast(str, algorithm)).key
        except (jwt.PyJWKError, ValueError) as exc:
            raise OidcError("OIDC signing key is invalid") from exc

    def validate_id_token(
        self,
        document: DiscoveryDocument,
        token: str,
        *,
        issuer_url: str,
        client_id: str,
        nonce: str,
        org_id: str | None,
        provider: str | None = "custom",
    ) -> OidcIdentity:
        key = self._signing_key(document.jwks_uri, token)
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=ALLOWED_ALGORITHMS,
                audience=client_id,
                issuer=issuer_url,
                leeway=60,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.InvalidTokenError as exc:
            raise OidcError(f"OIDC ID token is invalid: {exc}") from exc
        audience = claims.get("aud")
        exact_audience = audience == client_id or (
            isinstance(audience, list) and len(audience) == 1 and audience[0] == client_id
        )
        if not exact_audience:
            raise OidcError("OIDC ID token audience does not exactly match this client")
        if claims.get("iss") != issuer_url:
            raise OidcError("OIDC ID token issuer does not exactly match the configured issuer")
        try:
            issued_at = int(cast(int | float | str, claims["iat"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise OidcError("OIDC ID token has no valid issued-at time") from exc
        if issued_at > int(time.time()) + 60:
            raise OidcError("OIDC ID token issued-at time is in the future")
        if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
            raise OidcError("OIDC ID token nonce does not match this sign-in attempt")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise OidcError("OIDC ID token has no subject")
        token_org = _first_string(claims, ORG_CLAIMS)
        if org_id is not None and token_org != org_id:
            raise OidcError("This account belongs to a different organization")
        role_claims = GEORG_ROLE_CLAIMS if provider == "georg" else CUSTOM_ROLE_CLAIMS
        role = _first_string(claims, role_claims)
        if role not in ACCEPTED_ROLES:
            raise OidcError(
                "This account has no Georg role; ask your identity administrator to assign one"
            )
        name = claims.get("name")
        email = claims.get("email")
        preferred = claims.get("preferred_username")
        display_name = (
            name
            if isinstance(name, str) and name
            else (email if isinstance(email, str) and email else subject)
        )
        username_source = preferred if isinstance(preferred, str) and preferred else display_name
        username = _username(username_source)
        return OidcIdentity(
            subject=subject,
            role=role,
            display_name=display_name,
            email=email if isinstance(email, str) and email else None,
            email_verified=claims.get("email_verified") is True,
            username=username,
            external_id=f"oidc:{issuer_url}:{subject}",
            org_id=token_org,
        )


def _first_string(claims: dict[str, Any], names: tuple[str, ...]) -> str | None:
    for name in names:
        value = claims.get(name)
        if isinstance(value, str) and value:
            return value
    return None


def _username(value: str) -> str:
    local = value.split("@", 1)[0].strip().lower()
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in local).strip(".-_")
    return cleaned or "oidc-user"


def end_session_url(
    document: DiscoveryDocument,
    *,
    client_id: str,
    post_logout_redirect_uri: str,
) -> str | None:
    if document.end_session_endpoint is None:
        return None
    query = urlencode(
        {"client_id": client_id, "post_logout_redirect_uri": post_logout_redirect_uri}
    )
    endpoint = document.end_session_endpoint
    return endpoint + ("&" if "?" in endpoint else "?") + query
