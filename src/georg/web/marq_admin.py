# SPDX-License-Identifier: AGPL-3.0-only
"""Admin UI for connecting Georg Media to a church's Marq workspace."""

import hmac
import secrets
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, cast

import httpx
from fastapi import Depends, FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session, sessionmaker
from starlette.responses import Response

from georg.core.errors import ConfigError
from georg.core.secrets import load_secret_box
from georg.db.marq_store import (
    MARQ_DPIS,
    Dpi,
    MarqRepository,
    MarqSettings,
    TokenMode,
    validate_settings,
)
from georg.db.repositories import AuditRepository
from georg.marq.client import MarqClient, MarqError, authorize_url, exchange_code
from georg.web.auth import CurrentUser

SESSION_MARQ_STATE = "marq_oauth_state"


def _clean(value: str) -> str | None:
    value = value.strip()
    return value or None


def register_marq_routes(
    app: FastAPI,
    *,
    sessions: sessionmaker[Session],
    readers: sessionmaker[Session],
    admin_user: Callable[..., CurrentUser],
    render: Callable[..., HTMLResponse],
    redirect: Callable[[str], Response],
    flash: Callable[..., None],
    marq_transport: httpx.BaseTransport | None = None,
) -> None:
    Admin = Annotated[CurrentUser, Depends(admin_user)]

    def audit(
        session: Session, actor: CurrentUser, action: str, target: str | None, **detail: Any
    ) -> None:
        AuditRepository(session).add(actor.id, action, target, detail)

    def secrets_key_configured() -> bool:
        try:
            return load_secret_box() is not None
        except ConfigError:
            return False

    def load_settings() -> tuple[MarqSettings, str | None]:
        try:
            with readers() as session:
                return MarqRepository(session).load(), None
        except ConfigError as exc:
            return MarqSettings(), str(exc)

    def page(
        request: Request,
        user: CurrentUser,
        *,
        error: str | None = None,
        test_error: str | None = None,
        folders: list[dict[str, Any]] | None = None,
        projects: list[dict[str, Any]] | None = None,
    ) -> HTMLResponse:
        settings, load_error = load_settings()
        return render(
            request,
            "admin_marq.html",
            {
                "settings": settings,
                "dpis": MARQ_DPIS,
                "error": error or load_error,
                "test_error": test_error,
                "folders": folders or [],
                "projects": projects or [],
                "secrets_key_configured": secrets_key_configured(),
                "has_client_secret": bool(settings.client_secret),
            },
            user=user,
            status_code=400 if error else 200,
        )

    @app.get("/admin/marq", response_class=HTMLResponse)
    def marq_page(request: Request, user: Admin) -> HTMLResponse:
        return page(request, user)

    @app.post("/admin/marq/settings", response_class=HTMLResponse)
    def save_marq_settings(
        request: Request,
        user: Admin,
        client_id: Annotated[str, Form()] = "",
        client_secret: Annotated[str, Form()] = "",
        token_mode: Annotated[str, Form()] = "account",
        folder_id: Annotated[str, Form()] = "",
        dpi: Annotated[str, Form()] = "150",
        enabled: Annotated[bool, Form()] = False,
    ) -> Response:
        try:
            with sessions.begin() as session:
                repo = MarqRepository(session)
                try:
                    current = repo.load()
                    unreadable = False
                except ConfigError:
                    # A replaced encryption key must not make the encrypted row a trap door:
                    # fresh credentials can replace it even though old values are unreadable.
                    current = MarqSettings()
                    unreadable = True
                if unreadable and not (_clean(client_id) and _clean(client_secret)):
                    raise ConfigError(
                        "The saved Marq settings cannot be read; enter both the client ID "
                        "and client secret to replace them."
                    )
                if token_mode not in ("account", "user"):
                    raise ConfigError("Choose the Marq account or user token type.")
                if dpi not in MARQ_DPIS:
                    raise ConfigError("Choose a supported Marq PDF export DPI.")
                next_client_id = _clean(client_id)
                grant_changed = (
                    next_client_id != current.client_id or token_mode != current.token_mode
                )
                replacement = validate_settings(
                    MarqSettings(
                        enabled=enabled,
                        client_id=next_client_id,
                        client_secret=_clean(client_secret) or current.client_secret,
                        token_mode=cast(TokenMode, token_mode),
                        folder_id=_clean(folder_id),
                        dpi=cast(Dpi, dpi),
                        access_token=None if grant_changed else current.access_token,
                        refresh_token=None if grant_changed else current.refresh_token,
                        expires_at=None if grant_changed else current.expires_at,
                    )
                )
                if replacement.enabled and not replacement.configured:
                    raise ConfigError("Enter the Marq client ID and client secret before enabling.")
                repo.save(replacement, updated_by=user.id)
                audit(
                    session,
                    user,
                    "marq.settings",
                    "marq",
                    enabled=replacement.enabled,
                    token_mode=replacement.token_mode,
                    folder_id=replacement.folder_id,
                    dpi=replacement.dpi,
                )
        except ConfigError as exc:
            return page(request, user, error=str(exc))
        flash(request, "Saved Marq settings.")
        return redirect("/admin/marq")

    @app.post("/admin/marq/connect")
    def connect_marq(request: Request, user: Admin) -> Response:
        try:
            with readers() as session:
                settings = MarqRepository(session).load()
        except ConfigError as exc:
            flash(request, f"Marq is not ready: {exc}", "error")
            return redirect("/admin/marq")
        if not settings.configured:
            flash(request, "Save the Marq client ID and client secret first.", "error")
            return redirect("/admin/marq")
        assert settings.client_id is not None
        state = secrets.token_urlsafe(32)
        request.session[SESSION_MARQ_STATE] = state
        callback = str(request.url_for("marq_callback"))
        return redirect(
            authorize_url(
                token_mode=settings.token_mode,
                client_id=settings.client_id,
                redirect_uri=callback,
                state=state,
            )
        )

    @app.get("/admin/marq/callback")
    def marq_callback(
        request: Request,
        user: Admin,
        code: Annotated[str | None, Query()] = None,
        state: Annotated[str | None, Query()] = None,
        error: Annotated[str | None, Query()] = None,
    ) -> Response:
        expected = request.session.get(SESSION_MARQ_STATE)
        if (
            not isinstance(expected, str)
            or not isinstance(state, str)
            or not hmac.compare_digest(expected, state)
        ):
            flash(
                request, "Marq connection expired or failed its security check; try again.", "error"
            )
            return redirect("/admin/marq")
        request.session.pop(SESSION_MARQ_STATE, None)
        if error:
            flash(request, f"Marq authorization was not completed: {error}", "error")
            return redirect("/admin/marq")
        if not code:
            flash(request, "Marq did not return an authorization code.", "error")
            return redirect("/admin/marq")
        try:
            with readers() as session:
                settings = MarqRepository(session).load()
            if not settings.configured:
                raise ConfigError("Marq client credentials are not configured")
            assert settings.client_id is not None
            assert settings.client_secret is not None
            callback = str(request.url_for("marq_callback"))
            tokens = exchange_code(
                client_id=settings.client_id,
                client_secret=settings.client_secret,
                code=code,
                redirect_uri=callback,
                transport=marq_transport,
            )
            with sessions.begin() as session:
                MarqRepository(session).save_tokens(
                    access_token=tokens.access_token,
                    refresh_token=tokens.refresh_token,
                    expires_at=tokens.expires_at,
                    updated_by=user.id,
                )
                audit(session, user, "marq.connect", "marq")
        except (ConfigError, MarqError) as exc:
            flash(request, f"Could not connect Marq: {exc}", "error")
            return redirect("/admin/marq")
        flash(request, "Marq is connected.")
        return redirect("/admin/marq")

    @app.post("/admin/marq/disconnect")
    def disconnect_marq(request: Request, user: Admin) -> Response:
        try:
            with sessions.begin() as session:
                MarqRepository(session).clear_tokens(updated_by=user.id)
                audit(session, user, "marq.disconnect", "marq")
        except ConfigError as exc:
            flash(request, f"Could not disconnect Marq: {exc}", "error")
            return redirect("/admin/marq")
        flash(request, "Marq was disconnected. The client credentials remain saved.")
        return redirect("/admin/marq")

    @app.post("/admin/marq/test", response_class=HTMLResponse)
    def test_marq(request: Request, user: Admin) -> Response:
        try:
            with readers() as session:
                settings = MarqRepository(session).load()
            if not settings.authorized:
                raise ConfigError("Connect Marq before testing the connection.")
            assert settings.client_id is not None
            assert settings.client_secret is not None
            assert settings.access_token is not None
            assert settings.refresh_token is not None

            def persist(
                access_token: str,
                refresh_token: str,
                expires_at: datetime | None,
                expected_refresh_token: str,
            ) -> None:
                with sessions.begin() as session:
                    MarqRepository(session).save_tokens(
                        access_token=access_token,
                        refresh_token=refresh_token,
                        expires_at=expires_at,
                        expected_refresh_token=expected_refresh_token,
                    )

            with MarqClient(
                client_id=settings.client_id,
                client_secret=settings.client_secret,
                access_token=settings.access_token,
                refresh_token=settings.refresh_token,
                expires_at=settings.expires_at,
                persist_tokens=persist,
                transport=marq_transport,
                poll_interval=0.1,
                poll_timeout=5.0,
            ) as client:
                folders = client.list_folders(parent="home")
                projects = client.list_projects(parent=settings.folder_id)
            with sessions.begin() as session:
                audit(
                    session,
                    user,
                    "marq.test",
                    "marq",
                    folders=len(folders),
                    projects=len(projects),
                )
        except (ConfigError, MarqError) as exc:
            return page(request, user, test_error=str(exc))
        return page(request, user, folders=folders[:10], projects=projects[:10])
