# SPDX-License-Identifier: AGPL-3.0-only
"""Live handshake verification and the /admin/sign-in UI for WordPress SSO.

The two-step handshake (`verify_handshake`) is the lockout guard run before any
enabled configuration is saved or restored; the routes below implement the
status summary, quick-fill, write-only key handling, disable guard, and history
described in docs/adr/0005-ui-managed-wordpress-sso.md.
"""

import contextlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Final
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session, sessionmaker
from starlette.responses import Response

from georg.core.config import SECRET_PREFIX, GeorgConfig, resolve_secret
from georg.core.errors import ConfigError
from georg.core.secrets import (
    DB_SECRET_PLACEHOLDER,
    SECRETS_KEY_ENV,
    is_db_secret_ref,
    load_secret_box,
)
from georg.db.module_store import make_secret_resolver
from georg.db.oidc_auth_store import OidcAuthRepository
from georg.db.repositories import AuditRepository, ModuleConfigRepository, UserRepository
from georg.db.wordpress_auth_store import WordPressAuthRepository
from georg.modules.outputs.wordpress_signing import KEY_ID_PATTERN, GeorgSigner, decode_secret
from georg.notify import redact
from georg.web.auth import MIN_PASSWORD_LENGTH, CurrentUser, hash_password
from georg.web.env_secret_guard import ENV_REF_FORM_ERROR, is_env_ref_input, url_host_key

CHECK_TIMEOUT_S: Final = 10.0
SIGN_IN_ACTION: Final = "georg_sign_in"
PROBE_KEY: Final = "georg:check:probe"

ClientFactory = Callable[..., httpx.Client]


def default_client_factory(**kwargs: Any) -> httpx.Client:
    return httpx.Client(**kwargs)


@dataclass(frozen=True)
class HandshakeResult:
    ok: bool
    message: str
    warning: str | None = None
    bridge_version: str | None = None
    wp_admins: tuple[dict[str, Any], ...] = ()
    """WordPress users with the Georg admin role from the users endpoint."""


def _version_tuple(text: str) -> tuple[int, ...] | None:
    try:
        return tuple(int(part) for part in text.strip().split("."))
    except ValueError:
        return None


def _pad(version: tuple[int, ...], length: int = 3) -> tuple[int, ...]:
    return version + (0,) * (length - len(version)) if len(version) < length else version


def _normalized_georg_url(url: str) -> str:
    """Canonical scheme://host[:port][/path] for comparing Georg's public address."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    host = parts.hostname.lower() if parts.hostname else ""
    if scheme not in ("http", "https") or not host:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default_port = 443 if scheme == "https" else 80
    if port is not None and port != default_port:
        host += f":{port}"
    path = parts.path.rstrip("/")
    return f"{scheme}://{host}{path}"


def verify_handshake(
    site_url: str,
    key_id: str,
    secret_key: str,
    *,
    allow_insecure_http: bool = False,
    georg_base_url: str | None = None,
    client_factory: ClientFactory = default_client_factory,
    redact_values: list[str] | None = None,
) -> HandshakeResult:
    """Verify a candidate WordPress sign-in configuration against the live site.

    Step 1 is a signed `GET /wp-json/georg/v1/users` (plugin presence, key
    validity, at least one WordPress admin); step 2 is the browser sign-in
    endpoint's 302-vs-503 readiness probe. georg-bridge 0.8.0 readiness metadata
    is then checked when present (a missing field means an older bridge), and the
    optional bridge version advisory is non-blocking. `secret_key` is the
    base64url plaintext key; it is never included in any message.
    """
    secrets = [secret_key, *(redact_values or [])]

    def finish(result: HandshakeResult) -> HandshakeResult:
        return HandshakeResult(
            result.ok,
            redact(result.message, secrets),
            redact(result.warning, secrets) if result.warning else None,
            result.bridge_version,
            result.wp_admins,
        )

    try:
        site = urlsplit(site_url)
    except ValueError:
        return finish(
            HandshakeResult(False, "Enter the full website address, e.g. https://www.example.org.")
        )
    if site.scheme == "http" and not allow_insecure_http:
        return finish(
            HandshakeResult(
                False,
                "The website address must use https://. Allowing insecure http is "
                "an advanced setting for local testing only.",
            )
        )
    if site.scheme not in ("http", "https") or not site.netloc:
        return finish(
            HandshakeResult(False, "Enter the full website address, e.g. https://www.example.org.")
        )
    try:
        secret = decode_secret(secret_key)
    except ValueError as exc:
        return finish(HandshakeResult(False, f"The signing key is not valid: {exc}"))
    base = site_url.rstrip("/")
    rest_path = site.path.rstrip("/") + "/wp-json"
    try:
        signer = GeorgSigner(key_id, secret, rest_path=rest_path)
    except ValueError as exc:
        return finish(HandshakeResult(False, str(exc)))

    try:
        with client_factory(timeout=CHECK_TIMEOUT_S, auth=signer) as client:
            users_response = client.get(base + "/wp-json/georg/v1/users")
    except httpx.TimeoutException:
        return finish(
            HandshakeResult(
                False,
                f"No answer from {base} within {CHECK_TIMEOUT_S:.0f} s. "
                "Check the website address and that the site is reachable.",
            )
        )
    except httpx.HTTPError as exc:
        return finish(
            HandshakeResult(False, f"Could not connect to {base}: {exc.__class__.__name__}.")
        )

    def _json_dict(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    if users_response.status_code == 404:
        code = _json_dict(users_response).get("code")
        if code == "rest_no_route":
            return finish(
                HandshakeResult(
                    False,
                    "The georg-bridge plugin is missing on this site or older than 0.5.0; "
                    "WordPress sign-in needs georg-bridge 0.5.0 or newer.",
                )
            )
        return finish(
            HandshakeResult(
                False,
                f"{base} did not answer like a WordPress site running georg-bridge "
                f"(HTTP 404). Check the website address.",
            )
        )
    if users_response.status_code in (401, 403):
        detail = str(_json_dict(users_response).get("message") or "")
        hint = detail if "clock" in detail.lower() or "time" in detail.lower() else ""
        message = (
            "The website rejected the signing key or key ID. Check that the key ID "
            "and key match an entry in the site's GEORG_BRIDGE_KEYS."
        )
        if hint:
            message = (
                "The website rejected the request because of clock drift; make sure "
                "this server and the website server both keep accurate time."
            )
        return finish(HandshakeResult(False, message))
    if users_response.status_code == 503:
        return finish(
            HandshakeResult(
                False,
                "The site's georg-bridge has no signing keys configured "
                "(GEORG_BRIDGE_KEYS is not defined in wp-config.php).",
            )
        )
    if users_response.status_code != 200:
        return finish(
            HandshakeResult(
                False,
                f"Unexpected answer (HTTP {users_response.status_code}) from the website's "
                "georg-bridge users endpoint.",
            )
        )
    users_payload = _json_dict(users_response)
    raw_users = users_payload.get("users", [])
    users = raw_users if isinstance(raw_users, list) else []
    wp_admins = tuple(u for u in users if isinstance(u, dict) and u.get("georg_role") == "admin")
    if not wp_admins:
        return finish(
            HandshakeResult(
                False,
                "The connection works, but no WordPress user on this site has the "
                "Georg admin role. Grant the admin role to at least one website user first.",
            )
        )

    try:
        with client_factory(timeout=CHECK_TIMEOUT_S) as plain:
            signin_response = plain.get(
                base + "/wp-admin/admin-post.php",
                params={"action": SIGN_IN_ACTION},
                follow_redirects=False,
            )
    except httpx.TimeoutException:
        return finish(
            HandshakeResult(False, f"No answer from {base} within {CHECK_TIMEOUT_S:.0f} s.")
        )
    except httpx.HTTPError as exc:
        return finish(
            HandshakeResult(False, f"Could not connect to {base}: {exc.__class__.__name__}.")
        )
    if signin_response.status_code == 503:
        return finish(
            HandshakeResult(
                False,
                "The sign-in endpoint is not ready: GEORG_BRIDGE_GEORG_URL is not "
                "defined in the site's wp-config.php.",
            )
        )
    location = signin_response.headers.get("location", "")
    if signin_response.status_code != 302 or "wp-login.php" not in location:
        return finish(
            HandshakeResult(
                False,
                f"Unexpected answer (HTTP {signin_response.status_code}) from the sign-in "
                "endpoint; expected a redirect to wp-login.php.",
            )
        )

    bridge_version: str | None = None
    users_version = users_payload.get("version")
    if isinstance(users_version, str):
        bridge_version = users_version
    warning: str | None = None
    probe_payload: dict[str, Any] = {}
    try:
        with client_factory(timeout=CHECK_TIMEOUT_S, auth=signer) as client:
            probe = client.get(base + f"/wp-json/georg/v1/sermons/{PROBE_KEY}/status")
        probe_payload = _json_dict(probe)
        version = probe_payload.get("version")
        if isinstance(version, str) and bridge_version is None:
            bridge_version = version
        if bridge_version is not None:
            parsed = _version_tuple(bridge_version)
            if parsed is not None and _pad(parsed) < (0, 6, 0):
                warning = (
                    f"georg-bridge {bridge_version} is installed, but combined sign-out "
                    "(signing out of the website when signing out of Georg) requires "
                    "georg-bridge 0.6.0 or newer."
                )
    except httpx.HTTPError:
        pass

    readiness_payload = users_payload if "georg_url" in users_payload else probe_payload
    if "georg_url" in readiness_payload:
        reported_url = readiness_payload.get("georg_url")
        reported_text = reported_url.strip() if isinstance(reported_url, str) else ""
        expected_url = _normalized_georg_url(georg_base_url or "")
        reported_normalized = _normalized_georg_url(reported_text)
        if not reported_text or not reported_normalized:
            return finish(
                HandshakeResult(
                    False,
                    "The site's georg-bridge reports an empty or invalid "
                    f"GEORG_BRIDGE_GEORG_URL; Georg's public address is "
                    f"{georg_base_url or 'not configured'}. Update GEORG_BRIDGE_GEORG_URL "
                    "in wp-config.php to Georg's public address before enabling WordPress SSO.",
                )
            )
        if not expected_url or reported_normalized != expected_url:
            return finish(
                HandshakeResult(
                    False,
                    "The site's GEORG_BRIDGE_GEORG_URL "
                    f"({reported_text}) does not match Georg's public address "
                    f"({georg_base_url or 'not configured'}). Update GEORG_BRIDGE_GEORG_URL "
                    "in wp-config.php to Georg's public address before enabling WordPress SSO.",
                )
            )

    return finish(
        HandshakeResult(
            True,
            "Connection verified: the key works, the sign-in endpoint is ready, "
            "and at least one WordPress user has the Georg admin role.",
            warning=warning,
            bridge_version=bridge_version,
            wp_admins=wp_admins,
        )
    )


def key_status(key_ref: str | None, *, has_ciphertext: bool, box_configured: bool) -> str:
    """Human-readable status of the write-only key field (never reveals plaintext)."""
    if key_ref == DB_SECRET_PLACEHOLDER or (key_ref and is_db_secret_ref(key_ref)):
        if not has_ciphertext:
            return "Missing (re-enter after export)"
        if not box_configured:
            return f"Saved in Georg ({SECRETS_KEY_ENV} not set)"
        return "Saved in Georg"
    if isinstance(key_ref, str) and key_ref.startswith(SECRET_PREFIX):
        env_name = key_ref.removeprefix(SECRET_PREFIX)
        state = "set" if os.environ.get(env_name) else "missing"
        return f"From server ({key_ref} — {state})"
    if key_ref in (None, ""):
        return "Not set"
    return "Saved in Georg"


def plaintext_key(
    repo: WordPressAuthRepository, key_ref: str | None, version_id: int | None
) -> str:
    """Resolve the plaintext key for a stored reference; raises ConfigError otherwise."""
    if key_ref is None:
        raise ConfigError("no signing key is configured")
    if key_ref.startswith(SECRET_PREFIX):
        return resolve_secret(key_ref)
    if key_ref == DB_SECRET_PLACEHOLDER or is_db_secret_ref(key_ref):
        if version_id is None:
            raise ConfigError("stored key is missing")
        plaintext = repo.decrypt_secrets(version_id).get("key")
        if not plaintext:
            raise ConfigError("stored key is missing (re-enter it)")
        return plaintext
    return key_ref


class SignInFormProblem(Exception):
    """A submitted sign-in form is invalid; the message is shown to the admin."""


def _strip_userinfo(url: str) -> str:
    """Drop any `user:password@` credentials from a website address before storing it."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if port is not None:
        host += f":{port}"
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def oidc_verified_signin_path(session: Session) -> bool:
    """True when an enabled OIDC configuration has a proven real sign-in (ADR 0008 §4).

    An enabled-and-verified OIDC sign-in counts as a valid remaining sign-in
    path in the generalized Guard 2, alongside a local-password admin.
    """
    oidc_current = OidcAuthRepository(session).current_version()
    if not (
        oidc_current
        and oidc_current.enabled
        and oidc_current.last_worked_at is not None
        and oidc_current.issuer_url
    ):
        return False
    # A sign-in only proves an admin fallback when an active admin account is
    # linked to this issuer; a reviewer/viewer-only deployment must not count.
    prefix = f"oidc:{oidc_current.issuer_url}:"
    return any(
        user.role == "admin"
        and user.disabled_at is None
        and (user.external_id or "").startswith(prefix)
        for user in UserRepository(session).all()
    )


def _wp_admins_all_disabled(session: Session, wp_admins: tuple[dict[str, Any], ...]) -> bool:
    """True when every WordPress admin maps to a disabled Georg account.

    Matching mirrors the login callback: external id first, email only when no id
    matches, and an unmatched WordPress admin is fine because the callback creates
    their account on first sign-in.
    """
    users = UserRepository(session)
    for entry in wp_admins:
        wp_id = entry.get("id")
        local = users.by_external_id(str(wp_id)) if wp_id is not None else None
        if local is not None:
            # The callback signs in by external id first and never falls through to
            # email when it matches, so a disabled id match cannot sign in at all.
            if local.disabled_at is None:
                return False
            continue
        email = entry.get("email")
        candidate = users.by_email(email) if isinstance(email, str) and email else None
        if (
            candidate is not None
            and candidate.external_id is None
            and candidate.disabled_at is not None
        ):
            # The callback would link this account by email, but it is disabled.
            continue
        # An active email match signs in; anything else (no match, or an email
        # already linked elsewhere) makes the callback create a fresh account.
        return False
    return bool(wp_admins)


def register_signin_routes(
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
    client_factory: ClientFactory | None = None,
    extra_context: Callable[[Request], dict[str, Any]] | None = None,
) -> Callable[..., HTMLResponse]:
    """Register `/admin/sign-in` routes on `app`; returns the page renderer.

    `extra_context` merges additional template context (the OIDC sign-in
    section) into every render of the unified page.
    """

    def active_client_factory() -> ClientFactory:
        # Read the default at request time so tests can patch it after app creation.
        return client_factory or default_client_factory

    Admin = Annotated[CurrentUser, Depends(admin_user)]

    def effective_georg_base_url(request: Request) -> str:
        return (config.review.base_url or str(request.base_url)).rstrip("/")

    def audit(
        session: Session, actor: CurrentUser, action: str, target: str | None, **detail: Any
    ) -> None:
        AuditRepository(session).add(actor.id, action, target, detail)

    def box_configured() -> bool:
        try:
            return load_secret_box() is not None
        except ConfigError:
            return False

    def wordpress_outputs() -> list[dict[str, Any]]:
        """Enabled wordpress outputs usable for quick-fill; key details never leave the server."""
        found = []
        for output in config.outputs:
            if output.type != "wordpress":
                continue
            key = output.options.get("key")
            if output.options.get("base_url") and output.options.get("key_id"):
                found.append(
                    {
                        "name": output.name,
                        "base_url": output.options["base_url"],
                        "key_id": output.options["key_id"],
                        "reusable": bool(
                            isinstance(key, str)
                            and (
                                is_db_secret_ref(key)
                                or key == DB_SECRET_PLACEHOLDER
                                or key.startswith(SECRET_PREFIX)
                            )
                        ),
                    }
                )
        return found

    SOURCE_LABELS = {
        "toml_import": "Imported from config",
        "ui": "Edited",
        "restore": "Restored",
        "cli": "CLI",
    }

    def page_context(
        request: Request,
        *,
        form: dict[str, Any] | None = None,
        error: str | None = None,
        check: HandshakeResult | None = None,
    ) -> dict[str, Any]:
        with readers() as session:
            repo = WordPressAuthRepository(session)
            current = repo.current_version()
            versions = list(repo.versions())
            user_count = UserRepository(session).active_local_admin_count()
            _oidc_verified = oidc_verified_signin_path(session)
            local_admins = [
                u.username
                for u in UserRepository(session).all()
                if u.role == "admin" and u.disabled_at is None and u.password_hash != ""
            ]
            authors = {u.id: u.username for u in UserRepository(session).all()}
        by_id = {v.id: v.number for v in versions}
        history = [
            {
                "id": v.id,
                "number": v.number,
                "is_current": current is not None and v.id == current.id,
                "enabled": v.enabled,
                "site_url": v.site_url,
                "key_id": v.key_id,
                "key_source": key_status(
                    v.key_ref,
                    has_ciphertext=v.secrets_ciphertext is not None,
                    box_configured=box_configured(),
                ),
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
        if form is None:
            form = {
                "site_url": current.site_url if current else "",
                "key_id": current.key_id if current else "",
                "key_input": "",
                "enabled": bool(current and current.enabled),
                "allow_insecure_http": bool(current and current.allow_insecure_http),
                "reuse_output": "",
            }
        return {
            "current": current,
            "current_number": current.number if current else None,
            "mode_wordpress": bool(current and current.enabled),
            "last_worked_at": current.last_worked_at if current else None,
            "key_status": key_status(
                current.key_ref if current else None,
                has_ciphertext=bool(current and current.secrets_ciphertext),
                box_configured=box_configured(),
            ),
            "form": form,
            "outputs": wordpress_outputs(),
            "local_admin_count": user_count,
            "local_admin_names": local_admins,
            "oidc_verified_path": _oidc_verified,
            "other_signin_path": user_count >= 1 or _oidc_verified,
            "history": history,
            "error": error,
            "check": check,
            "min_password_length": MIN_PASSWORD_LENGTH,
            "secrets_key_configured": box_configured(),
            **(extra_context(request) if extra_context is not None else {}),
        }

    def signin_page(
        request: Request,
        user: CurrentUser,
        *,
        form: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> HTMLResponse:
        return render(
            request,
            "admin_signin.html",
            page_context(request, form=form, error=error),
            user=user,
            status_code=400 if error else 200,
        )

    @app.get("/admin/sign-in", response_class=HTMLResponse)
    def signin_admin(request: Request, user: Admin, fill: str = "") -> HTMLResponse:
        form = None
        if fill:
            output = next((o for o in wordpress_outputs() if o["name"] == fill), None)
            if output is not None:
                with readers() as session:
                    current = WordPressAuthRepository(session).current_version()
                    form = {
                        "site_url": output["base_url"],
                        "key_id": output["key_id"],
                        "key_input": "",
                        "enabled": bool(current and current.enabled),
                        "allow_insecure_http": bool(current and current.allow_insecure_http),
                        "reuse_output": output["name"] if output["reusable"] else "",
                    }
        return signin_page(request, user, form=form)

    def redaction_values(plaintext: str | None) -> list[str]:
        values = [plaintext] if plaintext else []
        with contextlib.suppress(ConfigError):
            values += (
                [make_secret_resolver(readers)(config.wordpress_auth.key)]
                if (config.wordpress_auth and config.wordpress_auth.key)
                else []
            )
        return values

    def resolve_form_key(
        key_input: str,
        reuse_output: str,
        current: Any,
        repo: WordPressAuthRepository,
        *,
        site_url: str = "",
        require_storage: bool = True,
    ) -> tuple[str | None, str | None, str, str]:
        """(key_ref for save, new secret plaintext or None, plaintext for testing, source label).

        A stored or output-reused key is only ever sent to the site it belongs to:
        reusing it for a different host would disclose a server-side secret to that host.
        """
        if key_input:
            if is_env_ref_input(key_input):
                raise SignInFormProblem(ENV_REF_FORM_ERROR)
            try:
                decode_secret(key_input)
            except ValueError as exc:
                raise SignInFormProblem(f"The signing key is not valid: {exc}") from None
            if require_storage and load_secret_box() is None:
                raise SignInFormProblem(
                    f"Saving a key in Georg requires {SECRETS_KEY_ENV} on the server."
                )
            return DB_SECRET_PLACEHOLDER, key_input, key_input, "database"
        if reuse_output:
            output_cfg = next((o for o in config.outputs if o.name == reuse_output), None)
            if output_cfg is None or output_cfg.type != "wordpress":
                raise SignInFormProblem(f"Output {reuse_output!r} was not found.")
            with readers() as session:
                module_repo = ModuleConfigRepository(session)
                mod = module_repo.by_name("output", reuse_output)
                if mod is None:
                    raise SignInFormProblem(f"Output {reuse_output!r} was not found.")
                version = module_repo.current_version(mod.id)
                stored_key = version.options.get("key")
                output_host = url_host_key(str(version.options.get("base_url") or ""))
                target_host = url_host_key(site_url)
                plaintext: str | None = None
                if isinstance(stored_key, str) and stored_key.startswith(SECRET_PREFIX):
                    if target_host and output_host and target_host != output_host:
                        raise SignInFormProblem(
                            "The output's key is a server environment reference bound to "
                            "the output's own website and is never sent to a different "
                            "address. Enter the signing key for this website directly."
                        )
                    return stored_key, None, resolve_secret(stored_key), "env"
                if isinstance(stored_key, str) and (
                    is_db_secret_ref(stored_key) or stored_key == DB_SECRET_PLACEHOLDER
                ):
                    if version.secrets_ciphertext is not None:
                        box = load_secret_box()
                        if box is None:
                            raise SignInFormProblem(
                                f"Reusing the saved key requires {SECRETS_KEY_ENV} on the server."
                            )
                        secrets = box.decrypt(
                            version.secrets_ciphertext,
                            module_config_id=version.module_config_id,
                            version_number=version.number,
                        )
                        plaintext = secrets.get("key")
                    if not plaintext:
                        raise SignInFormProblem(
                            f"Output {reuse_output!r} has no saved key to reuse."
                        )
                    return DB_SECRET_PLACEHOLDER, plaintext, plaintext, "database"
                if isinstance(stored_key, str) and stored_key:
                    return DB_SECRET_PLACEHOLDER, stored_key, stored_key, "database"
                raise SignInFormProblem(f"Output {reuse_output!r} has no saved key to reuse.")
        if current is None or not current.key_ref:
            raise SignInFormProblem("Enter the bridge signing key or reuse an output's key.")
        if site_url and url_host_key(current.site_url) != url_host_key(site_url):
            raise SignInFormProblem(
                "The stored signing key belongs to the current website and is never sent "
                "to a different address. Enter the signing key for the new website directly."
            )
        plaintext = plaintext_key(repo, current.key_ref, current.id)
        return current.key_ref, None, plaintext, "kept"

    def run_check_with_audit(
        request: Request,
        user: CurrentUser,
        *,
        site_url: str,
        key_id: str,
        plaintext: str,
        allow_insecure_http: bool,
    ) -> HandshakeResult:
        result = verify_handshake(
            site_url,
            key_id,
            plaintext,
            allow_insecure_http=allow_insecure_http,
            georg_base_url=effective_georg_base_url(request),
            client_factory=active_client_factory(),
            redact_values=redaction_values(plaintext),
        )
        try:
            urlsplit(site_url)
            audit_target = _strip_userinfo(site_url)
        except ValueError:
            audit_target = "<invalid url>"
        with sessions.begin() as session:
            audit(
                session,
                user,
                "wordpress_auth.check",
                audit_target,
                ok=result.ok,
                bridge_version=result.bridge_version,
            )
        return result

    @app.post("/admin/sign-in/test", response_class=HTMLResponse)
    def test_connection(
        request: Request,
        user: Admin,
        site_url: Annotated[str, Form()] = "",
        key_id: Annotated[str, Form()] = "",
        key: Annotated[str, Form()] = "",
        reuse_output: Annotated[str, Form()] = "",
        allow_insecure_http: Annotated[bool, Form()] = False,
    ) -> HTMLResponse:
        with readers() as session:
            repo = WordPressAuthRepository(session)
            current = repo.current_version()
            try:
                _, _, plaintext, _ = resolve_form_key(
                    key.strip(),
                    reuse_output.strip(),
                    current,
                    repo,
                    site_url=_strip_userinfo(site_url.strip().rstrip("/")),
                    require_storage=False,
                )
                result = run_check_with_audit(
                    request,
                    user,
                    site_url=_strip_userinfo(site_url.strip().rstrip("/")),
                    key_id=key_id.strip(),
                    plaintext=plaintext,
                    allow_insecure_http=allow_insecure_http,
                )
            except (SignInFormProblem, ConfigError) as exc:
                result = HandshakeResult(False, redact(str(exc), redaction_values(None)))
        from georg.core.checks import CheckResult

        message = result.message + (f" Warning: {result.warning}" if result.warning else "")
        return render(
            request,
            "_check_result.html",
            {"result": CheckResult(result.ok, message)},
            user=user,
        )

    @app.post("/admin/sign-in/save", response_class=HTMLResponse)
    def save_signin(
        request: Request,
        user: Admin,
        site_url: Annotated[str, Form()] = "",
        key_id: Annotated[str, Form()] = "",
        key: Annotated[str, Form()] = "",
        reuse_output: Annotated[str, Form()] = "",
        allow_insecure_http: Annotated[bool, Form()] = False,
        enabled: Annotated[bool, Form()] = False,
    ) -> Response:
        site_url = _strip_userinfo(site_url.strip().rstrip("/"))
        key_id = key_id.strip()
        form = {
            "site_url": site_url,
            "key_id": key_id,
            "key_input": "",
            "enabled": enabled,
            "allow_insecure_http": allow_insecure_http,
            "reuse_output": reuse_output.strip(),
        }
        try:
            # Validate the shape even for a disabled draft: an invalid value that
            # reaches the runtime configuration breaks every web request.
            try:
                parsed = urlsplit(site_url)
                host = parsed.netloc
            except ValueError:
                host = ""
                parsed = None
            if parsed is None or parsed.scheme not in ("http", "https") or not host:
                raise SignInFormProblem(
                    "Enter the full website address, e.g. https://www.example.org."
                )
            if parsed.scheme == "http" and not allow_insecure_http:
                raise SignInFormProblem(
                    "The website address must use https://. Allowing insecure http is "
                    "an advanced setting for local testing only."
                )
            if not KEY_ID_PATTERN.match(key_id):
                raise SignInFormProblem(
                    "The key ID may use only letters, digits, '.', '_' or '-' (at most 64)."
                )
            # Resolve the key and run the live handshake outside the write
            # transaction: network checks must never hold SQLite's write lock.
            with readers() as session:
                repo = WordPressAuthRepository(session)
                current = repo.current_version()
                current_version_id = current.id if current is not None else None
                key_ref, new_secret, plaintext, source_label = resolve_form_key(
                    key.strip(), reuse_output.strip(), current, repo, site_url=site_url
                )
                if current is not None and current.enabled and not enabled:
                    raise SignInFormProblem(
                        "WordPress sign-in is currently enabled; use the disable panel "
                        "below so the local-password lockout guard is checked."
                    )
            warning = None
            if enabled:
                result = verify_handshake(
                    site_url,
                    key_id,
                    plaintext,
                    allow_insecure_http=allow_insecure_http,
                    georg_base_url=effective_georg_base_url(request),
                    client_factory=active_client_factory(),
                    redact_values=redaction_values(plaintext),
                )
                if not result.ok:
                    raise SignInFormProblem(f"WordPress sign-in was not enabled: {result.message}")
                with readers() as session:
                    if _wp_admins_all_disabled(session, result.wp_admins):
                        raise SignInFormProblem(
                            "WordPress sign-in was not enabled: every WordPress user with "
                            "the Georg admin role matches a disabled Georg account, so no "
                            "administrator could sign in. Enable the account or grant the "
                            "role to another website user first."
                        )
                warning = result.warning
            with sessions.begin() as session:
                repo = WordPressAuthRepository(session)
                # Inside the write lock the current version must still be the one whose
                # key passed the handshake; a concurrent save starts verification over.
                if repo.row().current_version_id != current_version_id:
                    raise SignInFormProblem(
                        "The sign-in configuration changed while it was being verified. "
                        "Review the new settings and save again."
                    )
                version = repo.save(
                    enabled=enabled,
                    site_url=site_url,
                    key_id=key_id,
                    key_ref=key_ref,
                    allow_insecure_http=allow_insecure_http,
                    secret=new_secret,
                    source="ui",
                    created_by=user.id,
                )
                audit(
                    session,
                    user,
                    "wordpress_auth.save",
                    site_url,
                    version=version.number,
                    enabled=enabled,
                    site_url_value=site_url,
                    key_id=key_id,
                    allow_insecure_http=allow_insecure_http,
                    key_changed=new_secret is not None
                    or key_ref != (current.key_ref if current else None),
                    key_source=source_label,
                )
                if enabled:
                    audit(
                        session,
                        user,
                        "wordpress_auth.check",
                        site_url,
                        ok=True,
                        bridge_version=result.bridge_version,
                    )
        except SignInFormProblem as exc:
            return signin_page(
                request, user, form=form, error=redact(str(exc), redaction_values(None))
            )
        except ConfigError as exc:
            return signin_page(
                request, user, form=form, error=redact(str(exc), redaction_values(None))
            )
        apply_database_settings()
        message = f"Saved WordPress sign-in as v{version.number}" + (
            " and enabled it." if enabled else "."
        )
        if enabled:
            message += " Local password sessions no longer work; sign in through WordPress."
        if warning:
            message += f" Warning: {warning}"
        flash(request, message)
        return redirect("/admin/sign-in")

    def save_disabled(
        request: Request,
        user: CurrentUser,
        *,
        local_password: str | None,
    ) -> Response:
        try:
            with sessions.begin() as session:
                repo = WordPressAuthRepository(session)
                users = UserRepository(session)
                current = repo.current_version()
                if current is None or not current.enabled:
                    flash(request, "WordPress sign-in is already disabled.")
                    return redirect("/admin/sign-in")
                local_count = users.active_local_admin_count()
                oidc_path = oidc_verified_signin_path(session)
                local_password_set = False
                if local_count == 0 and not oidc_path:
                    if local_password is None:
                        raise SignInFormProblem(
                            "No local password admin exists. Set a local password for your "
                            "account below to disable WordPress sign-in safely."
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
                        site_url=current.site_url,
                        key_id=current.key_id,
                        key_ref=current.key_ref,
                        allow_insecure_http=current.allow_insecure_http,
                        source="ui",
                        created_by=user.id,
                    )
                except ConfigError:
                    # The stored key must never block recovery: if it cannot be
                    # decrypted, disable without carrying it forward (it shows as
                    # missing and can be re-entered later).
                    version = repo.save(
                        enabled=False,
                        site_url=current.site_url,
                        key_id=current.key_id,
                        key_ref=current.key_ref,
                        allow_insecure_http=current.allow_insecure_http,
                        source="ui",
                        created_by=user.id,
                        preserve_secrets=False,
                    )
                audit(
                    session,
                    user,
                    "wordpress_auth.disable",
                    current.site_url,
                    version=version.number,
                    via="ui",
                    local_password_set=local_password_set,
                )
        except SignInFormProblem as exc:
            return signin_page(request, user, error=str(exc))
        apply_database_settings()
        message = "WordPress sign-in is disabled; Georg usernames and passwords are back."
        if local_password_set:
            message += " Your local password is set. Set passwords for any other accounts in Users."
        flash(request, message)
        return redirect("/admin/sign-in")

    @app.post("/admin/sign-in/disable", response_class=HTMLResponse)
    def disable_signin(
        request: Request,
        user: Admin,
        password: Annotated[str, Form()] = "",
    ) -> Response:
        return save_disabled(request, user, local_password=password or None)

    @app.post("/admin/sign-in/restore/{version_id}", response_class=HTMLResponse)
    def restore_signin(request: Request, version_id: int, user: Admin) -> Response:
        try:
            with readers() as session:
                repo = WordPressAuthRepository(session)
                target = repo.get_version(version_id)
                current = repo.current_version()
                target_key_ref = target.key_ref
                target_enabled = target.enabled
                plaintext: str | None = None
                if target_enabled:
                    if not target.site_url or not target.key_id:
                        raise SignInFormProblem(
                            f"Cannot restore v{target.number}: it has no website address or key ID."
                        )
                    plaintext = plaintext_key(repo, target_key_ref, target.id)
                disabling = current is not None and current.enabled and not target_enabled
                if (
                    disabling
                    and not oidc_verified_signin_path(session)
                    and (UserRepository(session).active_local_admin_count() == 0)
                ):
                    raise SignInFormProblem(
                        f"Cannot restore v{target.number}: it disables WordPress sign-in but no "
                        "local password admin exists. Set a local password in the "
                        "disable panel first."
                    )
            if target_enabled and plaintext is not None:
                result = verify_handshake(
                    target.site_url or "",
                    target.key_id or "",
                    plaintext,
                    allow_insecure_http=target.allow_insecure_http,
                    georg_base_url=effective_georg_base_url(request),
                    client_factory=active_client_factory(),
                    redact_values=redaction_values(plaintext),
                )
                if not result.ok:
                    raise SignInFormProblem(f"Cannot restore v{target.number}: {result.message}")
                with readers() as session:
                    if _wp_admins_all_disabled(session, result.wp_admins):
                        raise SignInFormProblem(
                            f"Cannot restore v{target.number}: every WordPress user with "
                            "the Georg admin role matches a disabled Georg account."
                        )
            with sessions.begin() as session:
                repo = WordPressAuthRepository(session)
                live_current = repo.current_version()
                if (
                    live_current is not None
                    and live_current.enabled
                    and not target_enabled
                    and not oidc_verified_signin_path(session)
                    and UserRepository(session).active_local_admin_count() == 0
                ):
                    raise SignInFormProblem(
                        f"Cannot restore v{target.number}: it disables WordPress sign-in but no "
                        "local password admin exists. Set a local password in the "
                        "disable panel first."
                    )
                version = repo.restore(version_id, created_by=user.id)
                audit(
                    session,
                    user,
                    "wordpress_auth.restore",
                    version.site_url,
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

    return signin_page
