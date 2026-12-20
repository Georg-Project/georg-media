# SPDX-License-Identifier: AGPL-3.0-only
"""OIDC sign-in section of the unified /admin/sign-in page (ADR 0008 PR 3).

`verify_oidc_connection` is Guard 1's live verification (discovery, S256, JWKS
reachability, and the token-endpoint credential smoke check); the routes below
implement the IdP selector, write-only client secret handling, the generalized
lockout guard, and one-click restore described in
docs/adr/0008-ui-managed-oidc-sign-in.md.
"""

import contextlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Final
from urllib.parse import SplitResult, urlsplit

import httpx
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session, sessionmaker
from starlette.responses import Response

from georg.core.config import (
    GEORG_PLATFORM_OIDC_ISSUER,
    SECRET_PREFIX,
    GeorgConfig,
    resolve_secret,
)
from georg.core.errors import ConfigError
from georg.core.secrets import (
    DB_SECRET_PLACEHOLDER,
    SECRETS_KEY_ENV,
    is_db_secret_ref,
    load_secret_box,
)
from georg.db.module_store import make_secret_resolver
from georg.db.oidc_auth_store import OidcAuthRepository
from georg.db.repositories import AuditRepository, UserRepository
from georg.db.wordpress_auth_store import WordPressAuthRepository
from georg.notify import redact
from georg.web.auth import MIN_PASSWORD_LENGTH, CurrentUser, hash_password
from georg.web.wordpress_auth_admin import SignInFormProblem

CHECK_TIMEOUT_S: Final = 5.0
PROBE_CODE: Final = "georg-check-deliberately-invalid-code"
PROBE_VERIFIER: Final = "georg-check-deliberately-invalid-verifier-padded-to-43-chars"

ClientFactory = Callable[..., httpx.Client]


def default_oidc_client_factory(**kwargs: Any) -> httpx.Client:
    return httpx.Client(**kwargs)


@dataclass(frozen=True)
class OidcCheckStep:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class OidcCheckResult:
    ok: bool
    message: str
    steps: tuple[OidcCheckStep, ...] = ()
    advisories: tuple[str, ...] = ()


def _https_endpoints(document: dict[str, Any], names: tuple[str, ...]) -> list[str]:
    missing: list[str] = []
    for name in names:
        value = document.get(name)
        if not isinstance(value, str) or not value:
            missing.append(f"{name} is missing")
            continue
        try:
            scheme = urlsplit(value).scheme
        except ValueError:
            missing.append(f"{name} is not a valid URL")
            continue
        if scheme != "https":
            missing.append(f"{name} is not https")
    return missing


def verify_oidc_connection(
    issuer_url: str,
    client_id: str,
    client_secret: str | None,
    *,
    redirect_uri: str = "",
    client_factory: ClientFactory = default_oidc_client_factory,
    redact_values: list[str] | None = None,
) -> OidcCheckResult:
    """Guard 1: verify a candidate OIDC configuration against the live IdP.

    `client_secret` is plaintext when the client is confidential; it is never
    included in any step detail or message.
    """
    secrets = [v for v in [client_secret, *(redact_values or [])] if v]

    def finish(result: OidcCheckResult) -> OidcCheckResult:
        return OidcCheckResult(
            result.ok,
            redact(result.message, secrets),
            tuple(
                OidcCheckStep(step.name, step.ok, redact(step.detail, secrets))
                for step in result.steps
            ),
            tuple(redact(note, secrets) for note in result.advisories),
        )

    steps: list[OidcCheckStep] = []
    advisories: list[str] = []

    try:
        issuer: SplitResult | None = urlsplit(issuer_url)
    except ValueError:
        issuer = None
    if issuer is None or issuer.scheme != "https" or not issuer.netloc:
        return finish(
            OidcCheckResult(
                False,
                "The issuer URL must be a full https:// address, e.g. https://id.example.org.",
                (OidcCheckStep("Issuer URL", False, "not a valid https:// URL"),),
            )
        )
    base = issuer_url.rstrip("/")

    discovery_url = base + "/.well-known/openid-configuration"
    try:
        with client_factory(timeout=CHECK_TIMEOUT_S) as client:
            discovery_response = client.get(discovery_url)
    except httpx.TimeoutException:
        return finish(
            OidcCheckResult(
                False,
                f"No answer from {base} within {CHECK_TIMEOUT_S:.0f} s. "
                "Check the issuer URL and that the provider is reachable.",
                (OidcCheckStep("Discovery", False, "timed out"),),
            )
        )
    except httpx.HTTPError as exc:
        return finish(
            OidcCheckResult(
                False,
                f"Could not connect to {base}: {exc.__class__.__name__}.",
                (OidcCheckStep("Discovery", False, "connection failed"),),
            )
        )
    if discovery_response.status_code != 200:
        return finish(
            OidcCheckResult(
                False,
                f"The discovery document at {discovery_url} returned "
                f"HTTP {discovery_response.status_code}. Check the issuer URL.",
                (OidcCheckStep("Discovery", False, f"HTTP {discovery_response.status_code}"),),
            )
        )
    try:
        document = discovery_response.json()
    except ValueError:
        document = {}
    if not isinstance(document, dict):
        document = {}
    if document.get("issuer") != base and document.get("issuer") != issuer_url:
        return finish(
            OidcCheckResult(
                False,
                "The discovery document's issuer does not exactly match the configured "
                "issuer URL (character-for-character, including any trailing slash).",
                (
                    OidcCheckStep(
                        "Discovery",
                        False,
                        f"issuer is {document.get('issuer')!r}, expected {issuer_url!r}",
                    ),
                ),
            )
        )
    missing = _https_endpoints(document, ("authorization_endpoint", "token_endpoint", "jwks_uri"))
    # Runtime discovery (georg.web.oidc_auth) rejects non-https end_session_endpoint
    # too, so verification must apply the same check when it is advertised.
    if isinstance(document.get("end_session_endpoint"), str):
        missing += _https_endpoints(document, ("end_session_endpoint",))
    if missing:
        return finish(
            OidcCheckResult(
                False,
                "The discovery document is incomplete or insecure: " + "; ".join(missing) + ".",
                (OidcCheckStep("Discovery", False, "; ".join(missing)),),
            )
        )
    steps.append(OidcCheckStep("Discovery", True, "issuer matches, endpoints present and https"))
    if not isinstance(document.get("end_session_endpoint"), str):
        advisories.append(
            "The provider advertises no end_session_endpoint; signing out of Georg "
            "will not end the identity provider session."
        )

    methods = document.get("code_challenge_methods_supported")
    if isinstance(methods, list):
        flat = [m for m in methods if isinstance(m, str)]
        if "S256" not in flat:
            steps.append(
                OidcCheckStep("PKCE S256", False, "provider does not advertise S256 support")
            )
            return finish(
                OidcCheckResult(
                    False,
                    "The identity provider does not support the required PKCE S256 "
                    "code challenge method.",
                    tuple(steps),
                    tuple(advisories),
                )
            )
        steps.append(OidcCheckStep("PKCE S256", True, "S256 advertised"))
    else:
        steps.append(OidcCheckStep("PKCE S256", True, "not advertised; assumed supported"))
        advisories.append(
            "The provider does not advertise code_challenge_methods_supported; "
            "most providers support S256 without advertising it."
        )

    jwks_uri = str(document["jwks_uri"])
    try:
        with client_factory(timeout=CHECK_TIMEOUT_S) as client:
            jwks_response = client.get(jwks_uri)
    except httpx.TimeoutException:
        steps.append(OidcCheckStep("Signing keys (JWKS)", False, "timed out"))
        return finish(
            OidcCheckResult(
                False,
                "The signing-keys endpoint (jwks_uri) did not answer in time.",
                tuple(steps),
                tuple(advisories),
            )
        )
    except httpx.HTTPError as exc:
        steps.append(OidcCheckStep("Signing keys (JWKS)", False, "connection failed"))
        return finish(
            OidcCheckResult(
                False,
                f"Could not connect to the signing-keys endpoint: {exc.__class__.__name__}.",
                tuple(steps),
                tuple(advisories),
            )
        )
    keys: list[Any] = []
    if jwks_response.status_code == 200:
        try:
            payload = jwks_response.json()
        except ValueError:
            payload = {}
        if isinstance(payload, dict) and isinstance(payload.get("keys"), list):
            keys = payload["keys"]
    usable = [
        key
        for key in keys
        if isinstance(key, dict)
        and isinstance(key.get("kid"), str)
        and key.get("kid")
        and (
            key.get("alg") in ("RS256", "ES256")
            or ("alg" not in key and key.get("kty") in ("RSA", "EC"))
        )
    ]
    if not usable:
        steps.append(OidcCheckStep("Signing keys (JWKS)", False, "no RS256/ES256 keys reachable"))
        return finish(
            OidcCheckResult(
                False,
                "The signing-keys endpoint returned no usable RS256/ES256 keys.",
                tuple(steps),
                tuple(advisories),
            )
        )
    steps.append(OidcCheckStep("Signing keys (JWKS)", True, f"{len(usable)} usable key(s)"))

    token_endpoint = str(document["token_endpoint"])
    form = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code": PROBE_CODE,
        "code_verifier": PROBE_VERIFIER,
    }
    auth_methods = document.get("token_endpoint_auth_methods_supported")
    methods_flat = (
        tuple(m for m in auth_methods if isinstance(m, str))
        if isinstance(auth_methods, list)
        else ()
    )
    use_post_secret = (
        client_secret is not None
        and "client_secret_post" in methods_flat
        and "client_secret_basic" not in methods_flat
    )
    headers = {"accept": "application/json"}
    if client_secret is not None and use_post_secret:
        form["client_secret"] = client_secret
    elif client_secret is not None:
        import base64
        from urllib.parse import quote_plus

        credentials = quote_plus(client_id, safe="") + ":" + quote_plus(client_secret, safe="")
        headers["authorization"] = "Basic " + base64.b64encode(credentials.encode()).decode()
    probe_error: str | None = None
    probe_detail: str | None = None
    try:
        with client_factory(timeout=CHECK_TIMEOUT_S) as client:
            probe = client.post(token_endpoint, data=form, headers=headers)
        try:
            probe_body = probe.json()
        except ValueError:
            probe_body = {}
        if isinstance(probe_body, dict):
            error_value = probe_body.get("error")
            probe_error = error_value if isinstance(error_value, str) else None
            detail_value = probe_body.get("error_description")
            probe_detail = detail_value if isinstance(detail_value, str) else None
        if probe.status_code in (400, 401) and probe_error is None:
            probe_error = f"HTTP {probe.status_code}"
    except httpx.TimeoutException:
        steps.append(OidcCheckStep("Client credentials", False, "token endpoint timed out"))
        return finish(
            OidcCheckResult(
                False,
                "The token endpoint did not answer the credential check in time.",
                tuple(steps),
                tuple(advisories),
            )
        )
    except httpx.HTTPError as exc:
        steps.append(OidcCheckStep("Client credentials", False, "token endpoint unreachable"))
        return finish(
            OidcCheckResult(
                False,
                f"Could not reach the token endpoint: {exc.__class__.__name__}.",
                tuple(steps),
                tuple(advisories),
            )
        )

    if probe_error == "invalid_grant":
        steps.append(
            OidcCheckStep(
                "Client credentials",
                True,
                "client ID and secret are registered (invalid_grant as expected)",
            )
        )
        return finish(
            OidcCheckResult(
                True,
                "Connection verified: discovery, signing keys, and client credentials all pass.",
                tuple(steps),
                tuple(advisories),
            )
        )
    if probe_error in ("invalid_client", "unauthorized_client"):
        reason = (
            "the client ID or secret was rejected"
            if probe_error == "invalid_client"
            else "the client is not registered for the sign-in (authorization code) flow"
        )
        steps.append(
            OidcCheckStep("Client credentials", False, f"{probe_error}: {probe_detail or reason}")
        )
        return finish(
            OidcCheckResult(
                False,
                f"The identity provider rejected the client credentials ({probe_error}): "
                f"{reason}. Check the client ID and secret, and that the callback URL "
                "is registered at the provider.",
                tuple(steps),
                tuple(advisories),
            )
        )
    steps.append(
        OidcCheckStep(
            "Client credentials",
            False,
            f"unexpected answer ({probe_error or f'HTTP {probe.status_code}'})",
        )
    )
    return finish(
        OidcCheckResult(
            False,
            "The token endpoint did not confirm the client credentials: expected an "
            f"invalid_grant answer to a deliberately invalid code, got "
            f"{probe_error or f'HTTP {probe.status_code}'} instead.",
            tuple(steps),
            tuple(advisories),
        )
    )


def secret_status(secret_ref: str | None, *, has_ciphertext: bool, box_configured: bool) -> str:
    """Human-readable status of the write-only client secret field (never reveals plaintext)."""
    if secret_ref == DB_SECRET_PLACEHOLDER or (secret_ref and is_db_secret_ref(secret_ref)):
        if not has_ciphertext:
            return "Missing (re-enter after export)"
        if not box_configured:
            return f"Saved in Georg ({SECRETS_KEY_ENV} not set)"
        return "Saved in Georg"
    if isinstance(secret_ref, str) and secret_ref.startswith(SECRET_PREFIX):
        env_name = secret_ref.removeprefix(SECRET_PREFIX)
        state = "set" if os.environ.get(env_name) else "missing"
        return f"From server ({secret_ref} — {state})"
    if secret_ref in (None, ""):
        return "Not set — public PKCE client"
    return "Saved in Georg"


def plaintext_secret(
    repo: OidcAuthRepository, secret_ref: str | None, version_id: int | None
) -> str | None:
    """Resolve the plaintext client secret for a stored reference, if any."""
    if secret_ref is None:
        return None
    if secret_ref.startswith(SECRET_PREFIX):
        return resolve_secret(secret_ref)
    if secret_ref == DB_SECRET_PLACEHOLDER or is_db_secret_ref(secret_ref):
        if version_id is None:
            raise ConfigError("stored client secret is missing (re-enter it)")
        plaintext = repo.decrypt_secrets(version_id).get("client_secret")
        if not plaintext:
            raise ConfigError("stored client secret is missing (re-enter it)")
        return plaintext
    return secret_ref


def wordpress_signin_enabled(session: Session) -> bool:
    current = WordPressAuthRepository(session).current_version()
    return bool(current and current.enabled)


SOURCE_LABELS = {
    "toml_import": "Imported from config",
    "ui": "Edited",
    "restore": "Restored",
    "cli": "CLI",
}

PROVIDER_LABELS = {"georg": "Georg", "custom": "Custom OIDC"}


def make_oidc_context(
    config: GeorgConfig,
    readers: sessionmaker[Session],
) -> Callable[[Request], dict[str, Any]]:
    """Factory for the OIDC section context merged into the /admin/sign-in page."""

    def box_configured() -> bool:
        try:
            return load_secret_box() is not None
        except ConfigError:
            return False

    def build(request: Request) -> dict[str, Any]:
        with readers() as session:
            repo = OidcAuthRepository(session)
            current = repo.current_version()
            versions = list(repo.versions())
            users = UserRepository(session)
            local_admin_count = users.active_local_admin_count()
            local_admin_names = [
                u.username
                for u in users.all()
                if u.role == "admin" and u.disabled_at is None and u.password_hash != ""
            ]
            authors = {u.id: u.username for u in users.all()}
            wp_enabled = wordpress_signin_enabled(session)
        by_id = {v.id: v.number for v in versions}
        history = [
            {
                "id": v.id,
                "number": v.number,
                "is_current": current is not None and v.id == current.id,
                "enabled": v.enabled,
                "provider": (
                    PROVIDER_LABELS.get(v.provider or "", "—") if v.enabled or v.provider else "—"
                ),
                "issuer_url": v.issuer_url,
                "client_id": v.client_id,
                "created_at": v.created_at,
                "last_worked_at": v.last_worked_at,
                "author": (authors.get(v.created_by) if v.created_by is not None else "—") or "?",
                "source": SOURCE_LABELS.get(v.source, v.source),
                "restored_from": (
                    by_id.get(v.restored_from_version_id) if v.restored_from_version_id else None
                ),
            }
            for v in versions
        ]
        if current and current.provider in ("georg", "custom"):
            mode = current.provider
        else:
            mode = "disabled"
        base_url = (config.review.base_url or str(request.base_url)).rstrip("/")
        return {
            "oidc": {
                "current": current,
                "current_number": current.number if current else None,
                "enabled": bool(current and current.enabled),
                "mode": mode,
                "issuer_url": (current.issuer_url if current else "") or "",
                "client_id": (current.client_id if current else "") or "",
                "org_id": (current.org_id if current else "") or "",
                "secret_status": secret_status(
                    current.client_secret_ref if current else None,
                    has_ciphertext=bool(current and current.secrets_ciphertext),
                    box_configured=box_configured(),
                ),
                "last_worked_at": current.last_worked_at if current else None,
                "georg_issuer_default": GEORG_PLATFORM_OIDC_ISSUER,
                "callback_url": f"{base_url}/login/oidc/callback",
                "post_logout_url": f"{base_url}/login",
                "history": history,
                "local_admin_count": local_admin_count,
                "local_admin_names": local_admin_names,
                "wordpress_enabled": wp_enabled,
                "disable_allowed": wp_enabled or local_admin_count >= 1,
                "secrets_key_configured": box_configured(),
                "min_password_length": MIN_PASSWORD_LENGTH,
            }
        }

    return build


def register_oidc_signin_routes(
    app: FastAPI,
    *,
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    readers: sessionmaker[Session],
    admin_user: Callable[..., CurrentUser],
    render: Callable[..., HTMLResponse],
    redirect: Callable[[str], Response],
    flash: Callable[..., None],
    apply_database_settings: Callable[[], dict[str, Any]],
    signin_page: Callable[..., HTMLResponse],
    client_factory: ClientFactory | None = None,
) -> None:
    """Register the OIDC section's POST routes on `app` (GET is the unified page)."""

    def active_client_factory() -> ClientFactory:
        # Read the default at request time so tests can patch it after app creation.
        return client_factory or default_oidc_client_factory

    Admin = Annotated[CurrentUser, Depends(admin_user)]

    def audit(
        session: Session, actor: CurrentUser, action: str, target: str | None, **detail: Any
    ) -> None:
        AuditRepository(session).add(actor.id, action, target, detail)

    def redaction_values(plaintext: str | None) -> list[str]:
        values = [plaintext] if plaintext else []
        with contextlib.suppress(ConfigError):
            values += (
                [make_secret_resolver(readers)(config.oidc_auth.client_secret)]
                if (config.oidc_auth and config.oidc_auth.client_secret)
                else []
            )
        return values

    def resolve_form_secret(
        secret_input: str,
        clear_secret: bool,
        current: Any,
        repo: OidcAuthRepository,
        *,
        issuer_url: str = "",
        require_storage: bool = True,
    ) -> tuple[str | None, str | None, str | None, str]:
        """(secret_ref for save, new plaintext or None, plaintext for testing, source label).

        The stored secret is only reused when the issuer is unchanged: reusing it
        for a different provider would send one provider's secret to another.
        """
        if clear_secret:
            return None, None, None, "public"
        if secret_input:
            if secret_input.startswith(SECRET_PREFIX):
                return secret_input, None, resolve_secret(secret_input), "env"
            if require_storage and load_secret_box() is None:
                raise SignInFormProblem(
                    f"Saving a client secret in Georg requires {SECRETS_KEY_ENV} on the "
                    "server; use an env:NAME reference instead."
                )
            return DB_SECRET_PLACEHOLDER, secret_input, secret_input, "database"
        if current is None:
            return None, None, None, "public"
        if current.client_secret_ref in (None, ""):
            return None, None, None, "public"
        if issuer_url and current.issuer_url != issuer_url:
            raise SignInFormProblem(
                "The stored client secret belongs to the previous issuer and is never "
                "sent to a different provider. Enter the new provider's client secret, "
                "an env:NAME reference, or tick the public-client option."
            )
        plaintext = plaintext_secret(repo, current.client_secret_ref, current.id)
        return current.client_secret_ref, None, plaintext, "kept"

    def callback_url(request: Request) -> str:
        base_url = (config.review.base_url or str(request.base_url)).rstrip("/")
        return base_url + "/login/oidc/callback"

    def run_check(
        request: Request,
        user: CurrentUser,
        *,
        issuer_url: str,
        client_id: str,
        plaintext: str | None,
    ) -> OidcCheckResult:
        result = verify_oidc_connection(
            issuer_url,
            client_id,
            plaintext,
            redirect_uri=callback_url(request),
            client_factory=active_client_factory(),
            redact_values=redaction_values(plaintext),
        )
        with sessions.begin() as session:
            audit(
                session,
                user,
                "oidc_auth.check",
                issuer_url,
                ok=result.ok,
                steps=[{"name": s.name, "ok": s.ok, "detail": s.detail} for s in result.steps],
            )
        return result

    def check_html(request: Request, user: CurrentUser, result: OidcCheckResult) -> HTMLResponse:
        from georg.core.checks import CheckResult

        lines = []
        for step in result.steps:
            lines.append(("OK" if step.ok else "Failed") + f" — {step.name}: {step.detail}")
        message = result.message
        if lines:
            message += " " + " | ".join(lines)
        for note in result.advisories:
            message += f" Note: {note}"
        return render(
            request,
            "_check_result.html",
            {"result": CheckResult(result.ok, message)},
            user=user,
        )

    def merge_form_secret_for_check(
        secret_input: str,
        clear_secret: bool,
        repo: OidcAuthRepository,
        current: Any,
        issuer_url: str,
    ) -> str | None:
        _, _, plaintext, _ = resolve_form_secret(
            secret_input,
            clear_secret,
            current,
            repo,
            issuer_url=issuer_url,
            require_storage=False,
        )
        return plaintext

    @app.post("/admin/sign-in/oidc/test", response_class=HTMLResponse)
    def test_oidc_connection(
        request: Request,
        user: Admin,
        issuer_url: Annotated[str, Form()] = "",
        client_id: Annotated[str, Form()] = "",
        client_secret: Annotated[str, Form()] = "",
        clear_secret: Annotated[bool, Form()] = False,
    ) -> HTMLResponse:
        with readers() as session:
            repo = OidcAuthRepository(session)
            current = repo.current_version()
            try:
                plaintext = merge_form_secret_for_check(
                    client_secret.strip(), clear_secret, repo, current, issuer_url.strip()
                )
                result = run_check(
                    request,
                    user,
                    issuer_url=issuer_url.strip(),
                    client_id=client_id.strip(),
                    plaintext=plaintext,
                )
            except (SignInFormProblem, ConfigError) as exc:
                result = OidcCheckResult(False, redact(str(exc), redaction_values(None)))
        return check_html(request, user, result)

    def validate_enabled_form(mode: str, issuer_url: str, client_id: str, org_id: str) -> None:
        try:
            parsed = urlsplit(issuer_url)
            host = parsed.netloc
        except ValueError:
            host = ""
            parsed = None
        if parsed is None or parsed.scheme != "https" or not host:
            raise SignInFormProblem("The issuer URL must be a full https:// address.")
        if not client_id:
            raise SignInFormProblem("Enter the client ID registered at the identity provider.")
        if mode == "georg" and not org_id:
            raise SignInFormProblem(
                "Georg Platform sign-in requires the organization ID (org_id) so that "
                "only your organization's members can sign in."
            )

    @app.post("/admin/sign-in/oidc/save", response_class=HTMLResponse)
    def save_oidc(
        request: Request,
        user: Admin,
        oidc_mode: Annotated[str, Form()] = "disabled",
        issuer_url: Annotated[str, Form()] = "",
        client_id: Annotated[str, Form()] = "",
        client_secret: Annotated[str, Form()] = "",
        clear_secret: Annotated[bool, Form()] = False,
        org_id: Annotated[str, Form()] = "",
        enabled: Annotated[bool, Form()] = False,
        attest_admin: Annotated[bool, Form()] = False,
    ) -> Response:
        mode = oidc_mode if oidc_mode in ("disabled", "georg", "custom") else "disabled"
        issuer_url = issuer_url.strip()
        client_id = client_id.strip()
        pinned_org = org_id.strip() or None
        effective_enable = enabled and mode in ("georg", "custom")
        try:
            with readers() as session:
                repo = OidcAuthRepository(session)
                current = repo.current_version()
                current_version_id = current.id if current is not None else None
                if current is not None and current.enabled and not effective_enable:
                    raise SignInFormProblem(
                        "OIDC sign-in is currently enabled; use the disable panel "
                        "below so the lockout guard is checked."
                    )
            if mode == "disabled":
                if current is None:
                    flash(request, "OIDC sign-in is disabled; there is no configuration yet.")
                    return redirect("/admin/sign-in")
                with sessions.begin() as session:
                    repo = OidcAuthRepository(session)
                    version = repo.save(
                        enabled=False,
                        provider=current.provider,
                        issuer_url=current.issuer_url,
                        client_id=current.client_id,
                        client_secret_ref=current.client_secret_ref,
                        org_id=current.org_id,
                        source="ui",
                        created_by=user.id,
                    )
                    audit(
                        session,
                        user,
                        "oidc_auth.save",
                        current.issuer_url,
                        version=version.number,
                        enabled=False,
                        provider=current.provider,
                    )
                apply_database_settings()
                flash(
                    request,
                    f"Saved OIDC sign-in as v{version.number}; it remains disabled and the "
                    "stored configuration is preserved.",
                )
                return redirect("/admin/sign-in")
            validate_enabled_form(mode, issuer_url, client_id, pinned_org or "")
            with readers() as session:
                repo = OidcAuthRepository(session)
                secret_ref, new_secret, plaintext, source_label = resolve_form_secret(
                    client_secret.strip(), clear_secret, current, repo, issuer_url=issuer_url
                )
            check: OidcCheckResult | None = None
            if enabled:
                if not attest_admin:
                    raise SignInFormProblem(
                        "Confirm that at least one account with the Georg admin role exists "
                        "at the identity provider before enabling OIDC sign-in."
                    )
                check = verify_oidc_connection(
                    issuer_url,
                    client_id,
                    plaintext,
                    redirect_uri=callback_url(request),
                    client_factory=active_client_factory(),
                    redact_values=redaction_values(plaintext),
                )
                if not check.ok:
                    raise SignInFormProblem(f"OIDC sign-in was not enabled: {check.message}")
            with sessions.begin() as session:
                repo = OidcAuthRepository(session)
                if repo.row().current_version_id != current_version_id:
                    raise SignInFormProblem(
                        "The sign-in configuration changed while it was being verified. "
                        "Review the new settings and save again."
                    )
                version = repo.save(
                    enabled=enabled,
                    provider=mode,
                    issuer_url=issuer_url,
                    client_id=client_id,
                    client_secret_ref=secret_ref,
                    org_id=pinned_org,
                    secret=new_secret,
                    source="ui",
                    created_by=user.id,
                )
                audit(
                    session,
                    user,
                    "oidc_auth.save",
                    issuer_url,
                    version=version.number,
                    enabled=enabled,
                    provider=mode,
                    issuer_url_value=issuer_url,
                    client_id=client_id,
                    org_id=org_id,
                    secret_changed=new_secret is not None
                    or secret_ref != (current.client_secret_ref if current else None),
                    secret_source=source_label,
                )
                if enabled and check is not None:
                    audit(
                        session,
                        user,
                        "oidc_auth.check",
                        issuer_url,
                        ok=True,
                        steps=[
                            {"name": s.name, "ok": s.ok, "detail": s.detail} for s in check.steps
                        ],
                    )
        except SignInFormProblem as exc:
            return signin_page(request, user, error=redact(str(exc), redaction_values(None)))
        except ConfigError as exc:
            return signin_page(request, user, error=redact(str(exc), redaction_values(None)))
        apply_database_settings()
        message = f"Saved OIDC sign-in as v{version.number}" + (
            " and enabled it." if enabled else "."
        )
        if enabled:
            message += (
                " /login now offers OIDC sign-in above the local-password form; "
                "local passwords stay available as fallback."
            )
            if check is not None:
                for note in check.advisories:
                    message += f" Note: {note}"
        flash(request, message)
        return redirect("/admin/sign-in")

    @app.post("/admin/sign-in/oidc/disable", response_class=HTMLResponse)
    def disable_oidc(
        request: Request,
        user: Admin,
        password: Annotated[str, Form()] = "",
    ) -> Response:
        local_password = password or None
        try:
            with sessions.begin() as session:
                repo = OidcAuthRepository(session)
                users = UserRepository(session)
                current = repo.current_version()
                if current is None or not current.enabled:
                    flash(request, "OIDC sign-in is already disabled.")
                    return redirect("/admin/sign-in")
                other_path = wordpress_signin_enabled(session)
                local_count = users.active_local_admin_count()
                local_password_set = False
                if not other_path and local_count == 0:
                    if local_password is None:
                        raise SignInFormProblem(
                            "No other working sign-in path exists. Set a local password "
                            "for your account below to disable OIDC sign-in safely."
                        )
                    if len(local_password) < MIN_PASSWORD_LENGTH:
                        raise SignInFormProblem(
                            f"Passwords need at least {MIN_PASSWORD_LENGTH} characters."
                        )
                    users.set_password(user.id, hash_password(local_password))
                    local_password_set = True
                try:
                    version = repo.save(
                        enabled=False,
                        provider=current.provider,
                        issuer_url=current.issuer_url,
                        client_id=current.client_id,
                        client_secret_ref=current.client_secret_ref,
                        org_id=current.org_id,
                        source="ui",
                        created_by=user.id,
                    )
                except ConfigError:
                    # The stored secret must never block recovery: disable without
                    # carrying it forward when it cannot be decrypted.
                    version = repo.save(
                        enabled=False,
                        provider=current.provider,
                        issuer_url=current.issuer_url,
                        client_id=current.client_id,
                        client_secret_ref=current.client_secret_ref,
                        org_id=current.org_id,
                        source="ui",
                        created_by=user.id,
                        preserve_secrets=False,
                    )
                audit(
                    session,
                    user,
                    "oidc_auth.disable",
                    current.issuer_url,
                    version=version.number,
                    via="ui",
                    local_password_set=local_password_set,
                )
        except SignInFormProblem as exc:
            return signin_page(request, user, error=str(exc))
        apply_database_settings()
        message = "OIDC sign-in is disabled."
        if local_password_set:
            message += " Your local password is set. Set passwords for any other accounts in Users."
        flash(request, message)
        return redirect("/admin/sign-in")

    @app.post("/admin/sign-in/oidc/restore/{version_id}", response_class=HTMLResponse)
    def restore_oidc(request: Request, version_id: int, user: Admin) -> Response:
        try:
            with readers() as session:
                repo = OidcAuthRepository(session)
                target = repo.get_version(version_id)
                current = repo.current_version()
                plaintext: str | None = None
                if target.enabled:
                    if not target.issuer_url or not target.client_id:
                        raise SignInFormProblem(
                            f"Cannot restore v{target.number}: it has no issuer URL or client ID."
                        )
                    plaintext = plaintext_secret(repo, target.client_secret_ref, target.id)
                if (
                    current is not None
                    and current.enabled
                    and not target.enabled
                    and not wordpress_signin_enabled(session)
                    and UserRepository(session).active_local_admin_count() == 0
                ):
                    raise SignInFormProblem(
                        f"Cannot restore v{target.number}: it disables OIDC sign-in but no "
                        "other working sign-in path exists. Set a local password in the "
                        "disable panel first."
                    )
            if target.enabled:
                result = verify_oidc_connection(
                    target.issuer_url or "",
                    target.client_id or "",
                    plaintext,
                    redirect_uri=callback_url(request),
                    client_factory=active_client_factory(),
                    redact_values=redaction_values(plaintext),
                )
                if not result.ok:
                    raise SignInFormProblem(f"Cannot restore v{target.number}: {result.message}")
            with sessions.begin() as session:
                repo = OidcAuthRepository(session)
                live_current = repo.current_version()
                if (
                    live_current is not None
                    and live_current.enabled
                    and not target.enabled
                    and not wordpress_signin_enabled(session)
                    and UserRepository(session).active_local_admin_count() == 0
                ):
                    raise SignInFormProblem(
                        f"Cannot restore v{target.number}: it disables OIDC sign-in but no "
                        "other working sign-in path exists. Set a local password in the "
                        "disable panel first."
                    )
                version = repo.restore(version_id, created_by=user.id)
                audit(
                    session,
                    user,
                    "oidc_auth.restore",
                    version.issuer_url,
                    version=version.number,
                    restored_from=target.number,
                    enabled=version.enabled,
                )
        except SignInFormProblem as exc:
            return signin_page(request, user, error=redact(str(exc), redaction_values(None)))
        except ConfigError as exc:
            return signin_page(request, user, error=redact(str(exc), redaction_values(None)))
        apply_database_settings()
        flash(request, f"Restored v{target.number} as v{version.number}.")
        return redirect("/admin/sign-in")
