# SPDX-License-Identifier: AGPL-3.0-only
"""The web role: login, service list, sermon review, approval, and jobs."""

import hmac
import json
import os
import threading
import time
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Final
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import idna
from fastapi import Depends, FastAPI, Form, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import Response

from georg import __version__
from georg.core.config import GeorgConfig, OutputConfig
from georg.core.errors import ConfigError
from georg.core.secrets import DB_SECRET_PLACEHOLDER, oidc_auth_db_secret_ref
from georg.core.settings import replace_config
from georg.core.types import ServiceBoundaries
from georg.db.engine import session_factory
from georg.db.marq_store import marq_configured
from georg.db.models import USER_ROLES, Artifact, Publication, SermonRevision, Service
from georg.db.module_store import load_effective_config_if_changed, make_secret_resolver
from georg.db.oidc_auth_store import OidcAuthRepository
from georg.db.repositories import (
    ActivityRepository,
    ArtifactRepository,
    AuditRepository,
    IdentityRepository,
    NotCurrentRevisionError,
    NotFoundError,
    PreacherChoices,
    PublicationRepository,
    RepositoryError,
    SermonRepository,
    ServiceRepository,
    UserRepository,
)
from georg.db.types import utcnow
from georg.idle import EXEMPT_PATHS, ActivityMarker, idle_state
from georg.jobs.queue import JobInfo, JobQueue
from georg.pipeline.registry import build_output
from georg.pipeline.service import artifact_matches_source_parts, pending_request
from georg.pipeline.service_share import (
    PRIVATE_SERVICE_SHARE,
    SERVICE_SHARE_PROFILES,
    load_service_share,
    new_pending_share_state,
    part_refs_may_have_video,
    revoke_private_service_share,
    save_service_share,
    static_archive_share_config,
)
from georg.storage.base import ArtifactNotFoundError
from georg.storage.local import LocalStore
from georg.web import admin
from georg.web.admin import health_data, human_bytes
from georg.web.auth import (
    SESSION_USER,
    CsrfError,
    CurrentUser,
    Forbidden,
    LoginRequired,
    csrf_token,
    log_in,
    safe_next,
    verify_csrf,
    verify_password,
)
from georg.web.forms import (
    BOUNDARY_FIELDS,
    VIDEO_READINGS_ORIGIN,
    FormError,
    ReviewEdit,
    form_values,
    format_hms,
    format_hms_precise,
    format_tenths,
    parse_edit,
    reading_rows_for_display,
    title_repeats_occasion,
)
from georg.web.oidc_auth import (
    OIDC_AUTH_METHOD_KEY,
    OIDC_SESSION_DISPLAY_NAME,
    OIDC_SESSION_EXPIRES_AT,
    OIDC_SESSION_ISSUER,
    OIDC_SESSION_METHOD,
    OIDC_SESSION_ORG,
    OIDC_SESSION_SUBJECT,
    OIDC_SESSION_TTL_SECONDS,
    OIDC_STATE_COOKIE,
    OidcError,
    OidcProtocol,
    OidcState,
    end_session_url,
    new_pkce_verifier,
    pack_state,
    unpack_state,
)
from georg.web.wordpress_auth import (
    AUTH_CHECKED,
    AUTH_DISPLAY_NAME,
    AUTH_ROLE,
    AUTH_SITE,
    AUTH_STATE,
    AUTH_WP_USER,
    new_state,
    sign_in_url,
    sign_out_url,
    valid_return_url,
    verify_assertion,
)

SECRET_ENV: Final = "GEORG_SECRET_KEY"
SOURCE_URL_ENV: Final = "GEORG_SOURCE_URL"
DEFAULT_SOURCE_URL: Final = "/source.tar.gz"
SOURCE_TARBALL_ENV: Final = "GEORG_SOURCE_TARBALL"
DEFAULT_SOURCE_TARBALL: Final = "/app/source.tar.gz"
RENDER: Final = "render"
PUBLISH: Final = "publish"
DISCOVER: Final = "discover"
PROCESS: Final = "process"
ACTIVE_STATUSES: Final = ("queued", "running")
SEEK_RENDITION: Final = "service_hq"
PREVIEW_RENDITION: Final = "preview"
WEBSITE_CACHE_S: Final = 60.0
RECENT_DAYS: Final = 30
"""The Services list shows services fetched this recently, plus any needing attention."""
CONFLICT_STATUS: Final = "Website edited: needs decision"
ATTENTION_STATUSES: Final = (
    "Needs review",
    "Edited since approval",
    "Publish failed",
    CONFLICT_STATUS,
    "Processing failed",
)
CUT_PREVIEW_LABELS: Final = {"sermon_preview": "Sermon", "service_preview": "Service"}
"""Built-in low-quality copies of the cuts (`georg.pipeline.local.CUT_PREVIEWS`)."""
AUDIO_KINDS: Final = ("sermon_audio", "rendition")
SESSION_FLASH: Final = "flash"
SESSION_BREAK_GLASS: Final = "break_glass"


class _AccountDisabled(Exception):
    pass


_HERE = Path(__file__).parent
_SECURITY_HEADERS: Final = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


@dataclass(frozen=True)
class AudioFile:
    artifact: Artifact
    name: str
    origin_ms: int | None
    """Source-timeline position of the file's first sample, when known."""
    current: bool
    """Cut at the current revision's boundaries."""
    label: str = ""


def _bounds_key(b: ServiceBoundaries) -> list[int]:
    return [b.service_start_ms, b.sermon_start_ms, b.sermon_end_ms, b.service_end_ms]


def _flash(request: Request, message: str, level: str = "info") -> None:
    request.session.setdefault(SESSION_FLASH, []).append([level, message])


def _htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def _csp_origin(url: str) -> str | None:
    site = urlsplit(url)
    if not site.scheme or site.hostname is None:
        return None
    try:
        host = site.hostname.encode("ascii").decode("ascii")
    except UnicodeEncodeError:
        try:
            host = idna.encode(site.hostname, uts46=True).decode("ascii")
        except (UnicodeError, ValueError):
            return None
    try:
        port = site.port
    except ValueError:
        return None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if port is not None:
        host += f":{port}"
    return f"{site.scheme}://{host}"


def create_app(
    config: GeorgConfig,
    engine: Engine,
    *,
    secret_key: str | None = None,
    https_only: bool = False,
    store: LocalStore | None = None,
    queue: JobQueue | None = None,
    source_url: str | None = None,
    source_tarball: Path | None = None,
    activity: ActivityMarker | None = None,
    oidc_transport: httpx.BaseTransport | None = None,
    marq_transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    """Build the review UI. The session secret defaults to `$GEORG_SECRET_KEY`."""
    secret_key = secret_key or os.environ.get(SECRET_ENV)
    if not secret_key:
        raise ConfigError(f"environment variable {SECRET_ENV} is not set")
    file_config = config.model_copy(deep=True)
    store = store or LocalStore.for_data_dir(config.data_dir)
    queue = queue or JobQueue(engine)
    sessions = session_factory(engine)
    readers = session_factory(engine, immediate=False)
    source_url = source_url or os.environ.get(SOURCE_URL_ENV, DEFAULT_SOURCE_URL)
    tarball_path = source_tarball or Path(
        os.environ.get(SOURCE_TARBALL_ENV, DEFAULT_SOURCE_TARBALL)
    )
    explicit_activity = activity is not None
    if activity is None:
        activity = ActivityMarker.for_data_dir(config.data_dir)
    clock = activity.clock if activity is not None else utcnow
    started = clock()

    app = FastAPI(
        title="Georg",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(verify_csrf)],
    )
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret_key,
        session_cookie="georg_session",
        same_site="lax",
        https_only=https_only,
    )
    app.mount("/static", StaticFiles(directory=_HERE / "static"), name="static")
    templates = Jinja2Templates(directory=_HERE / "templates")
    templates.env.globals.update(version=__version__, source_url=source_url)
    templates.env.filters["hms"] = format_hms
    templates.env.filters["tenths"] = format_tenths

    current_fingerprint: str | None = None
    config_reload_lock = threading.Lock()
    oidc_protocol = OidcProtocol(oidc_transport)
    csp_cache: tuple[bool, str | None, bool, str | None, str | None, int | None, bool] | None = None
    csp_headers: dict[str, str] = {}
    marq_ready = False

    def reload_runtime_config(*, force: bool = False) -> None:
        nonlocal current_fingerprint, marq_ready
        with config_reload_lock:
            refreshed = load_effective_config_if_changed(
                file_config,
                readers,
                current_fingerprint=None if force else current_fingerprint,
                seed=force or current_fingerprint is None,
            )
            if refreshed is not None:
                effective, current_fingerprint = refreshed
                replace_config(config, effective)
                with readers() as session:
                    marq_ready = marq_configured(session)

    def force_reload_runtime_config() -> None:
        reload_runtime_config(force=True)

    def current_security_headers() -> dict[str, str]:
        nonlocal csp_cache, csp_headers
        auth = config.wordpress_auth
        oidc = config.oidc_auth
        state = (
            bool(auth and auth.enabled),
            auth.site_url if auth else None,
            bool(oidc and oidc.enabled),
            oidc.issuer_url if oidc else None,
            oidc.client_id if oidc else None,
            oidc.version_id if oidc else None,
            marq_ready,
        )
        if state != csp_cache:
            csp_cache = state
            csp_headers = dict(_SECURITY_HEADERS)
            origins: list[str] = []
            if state[0] and state[1] is not None:
                wordpress_origin = _csp_origin(state[1])
                if wordpress_origin:
                    origins.append(wordpress_origin)
            if state[2] and state[3] is not None:
                oidc_origins: list[str] = []
                try:
                    document = oidc_protocol.discovery(state[3])
                    for endpoint in (
                        document.authorization_endpoint,
                        document.end_session_endpoint,
                    ):
                        if endpoint is not None:
                            origin = _csp_origin(endpoint)
                            if origin and origin not in oidc_origins:
                                oidc_origins.append(origin)
                except OidcError:
                    issuer_origin = _csp_origin(state[3])
                    if issuer_origin:
                        oidc_origins.append(issuer_origin)
                for origin in oidc_origins:
                    if origin not in origins:
                        origins.append(origin)
            if state[6]:
                origins.append("https://app.marq.com")
            form_action = "form-action 'self'" + "".join(f" {origin}" for origin in origins)
            csp_headers["Content-Security-Policy"] = csp_headers["Content-Security-Policy"].replace(
                "form-action 'self'", form_action
            )
        return csp_headers

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        reload_runtime_config()
        if (
            activity is not None
            and (explicit_activity or config.idle_shutdown_minutes is not None)
            and request.url.path not in EXEMPT_PATHS
        ):
            activity.touch()
        response = await call_next(request)
        for name, value in current_security_headers().items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, _: LoginRequired) -> Response:
        target = "/login"
        if request.method == "GET" and request.url.path != "/":
            target += "?next=" + request.url.path
        if request.headers.get("hx-request"):
            return Response(status_code=401, headers={"HX-Redirect": target})
        return _redirect(target)

    @app.exception_handler(CsrfError)
    async def csrf_failed(request: Request, _: CsrfError) -> Response:
        return PlainTextResponse(
            "Form expired or invalid (CSRF check failed). Go back, reload, and try again.",
            status_code=403,
        )

    @app.exception_handler(Forbidden)
    async def forbidden(request: Request, exc: Forbidden) -> Response:
        return PlainTextResponse(str(exc) or "Not allowed.", status_code=403)

    @app.exception_handler(NotFoundError)
    async def not_found(request: Request, exc: NotFoundError) -> Response:
        return PlainTextResponse(str(exc), status_code=404)

    def db() -> Iterator[Session]:
        with readers() as session:
            yield session

    def refresh_wordpress_role(request: Request, session: Session, user_id: int) -> str | None:
        """Re-check a WordPress-linked user's role against the bridge about hourly.

        Returns the current role when the bridge answered, "none" when access is gone
        (the session is ended), and None when no check ran or it could not complete —
        outages neither end sessions nor lock anyone out. Break-glass sessions are
        never re-checked: they exist for when the bridge is broken.
        """
        auth = config.wordpress_auth
        if auth is None or not auth.enabled:
            return None
        if request.session.get(SESSION_BREAK_GLASS):
            return None
        checked = request.session.get(AUTH_CHECKED)
        if isinstance(checked, int) and time.time() - checked < 3600:
            return None
        row = UserRepository(session).get(user_id)
        if row.external_id is None:
            return None
        try:
            import httpx

            from georg.modules.outputs.wordpress_signing import GeorgSigner, decode_secret

            secret = decode_secret(make_secret_resolver(readers)(auth.key))
            base = auth.site_url.rstrip("/")
            rest = base + "/wp-json"
            from urllib.parse import urlsplit

            rest_path = urlsplit(base).path.rstrip("/") + "/wp-json"
            signer = GeorgSigner(auth.key_id, secret, rest_path=rest_path)
            with httpx.Client(timeout=5.0, auth=signer) as client:
                response = client.get(rest + "/georg/v1/users/" + row.external_id + "/role")
            if response.status_code == 404:
                # Only the bridge's own "no such user" ends the session; a 404 from a
                # broken or missing bridge (rest_no_route, or the web server's own
                # error page) is an outage, not a removal.
                try:
                    code = response.json().get("code")
                except ValueError:
                    code = None
                if code == "georg_no_user":
                    request.session.clear()
                    return "none"
                return None
            response.raise_for_status()
            role = str(response.json().get("georg_role", "none"))
            request.session[AUTH_CHECKED] = int(time.time())
            if role not in USER_ROLES:
                request.session.clear()
                return "none"
            if role != row.role:
                with sessions.begin() as writer:
                    UserRepository(writer).set_role(user_id, role)
            return role
        except Exception:
            request.session[AUTH_CHECKED] = int(time.time())
        return None

    def current_user(request: Request, session: Annotated[Session, Depends(db)]) -> CurrentUser:
        user_id = request.session.get(SESSION_USER)
        if not isinstance(user_id, int):
            raise LoginRequired
        try:
            user = UserRepository(session).get(user_id)
        except NotFoundError:
            request.session.clear()
            raise LoginRequired from None
        if user.disabled_at is not None:
            request.session.clear()
            raise LoginRequired
        wordpress_enabled = config.wordpress_auth is not None and config.wordpress_auth.enabled
        wordpress_session = isinstance(request.session.get(AUTH_WP_USER), int)
        if wordpress_session:
            same_site = (
                wordpress_enabled
                and config.wordpress_auth is not None
                and request.session.get(AUTH_SITE) == config.wordpress_auth.site_url
                and user.external_id is not None
            )
            if not same_site:
                request.session.clear()
                raise LoginRequired
        oidc_session = request.session.get(OIDC_AUTH_METHOD_KEY) == OIDC_SESSION_METHOD
        if oidc_session:
            oidc = config.oidc_auth
            expires_at = request.session.get(OIDC_SESSION_EXPIRES_AT)
            same_issuer = (
                oidc is not None
                and oidc.enabled
                and request.session.get(OIDC_SESSION_ISSUER) == oidc.issuer_url
            )
            # Pinning the organization in the session means changing org_id (or
            # adding one) ends sessions established under the old organization.
            same_org = oidc is not None and (
                oidc.org_id is None or request.session.get(OIDC_SESSION_ORG) == oidc.org_id
            )
            if (
                not isinstance(expires_at, int)
                or expires_at <= int(time.time())
                or not same_issuer
                or not same_org
            ):
                request.session.clear()
                raise LoginRequired
        checked_role = (
            refresh_wordpress_role(request, session, user_id) if wordpress_session else None
        )
        if checked_role == "none":
            raise LoginRequired
        role = checked_role or user.role
        if oidc_session:
            session_role = request.session.get(AUTH_ROLE)
            if not isinstance(session_role, str) or session_role not in USER_ROLES:
                request.session.clear()
                raise LoginRequired
            role = session_role
        display_name = request.session.get(AUTH_DISPLAY_NAME)
        if not isinstance(display_name, str):
            display_name = request.session.get(OIDC_SESSION_DISPLAY_NAME)
        return CurrentUser(
            user.id,
            user.username,
            role,
            user.email,
            display_name=display_name if isinstance(display_name, str) else None,
        )

    def editor_user(user: Annotated[CurrentUser, Depends(current_user)]) -> CurrentUser:
        if not user.can_edit:
            raise Forbidden("Viewers can look but not change anything.")
        return user

    DB = Annotated[Session, Depends(db)]
    User = Annotated[CurrentUser, Depends(current_user)]
    Editor = Annotated[CurrentUser, Depends(editor_user)]

    def render(
        request: Request,
        name: str,
        context: dict[str, Any],
        *,
        user: CurrentUser | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        fragment = name.startswith("_")
        flashes = [] if fragment else request.session.pop(SESSION_FLASH, [])
        return templates.TemplateResponse(
            request,
            name,
            {
                "user": user,
                "csrf_token": csrf_token(request),
                "flashes": flashes,
                "page_rejected": status_code >= 400,
                "wordpress_mode": config.wordpress_auth is not None
                and config.wordpress_auth.enabled,
                **context,
            },
            status_code=status_code,
        )

    def active_jobs(kind: str) -> list[JobInfo]:
        return [
            job
            for status in ACTIVE_STATUSES
            for job in queue.list(status=status)
            if job.kind == kind
        ]

    def process_jobs(service_id: int) -> list[JobInfo]:
        return [
            job
            for job in queue.list()
            if job.kind == PROCESS and job.payload.get("service_id") == service_id
        ]

    def private_share_job(service_id: int) -> JobInfo | None:
        return next(
            (
                job
                for job in active_jobs(PRIVATE_SERVICE_SHARE)
                if job.payload.get("service_id") == service_id
            ),
            None,
        )

    def private_share_revision_parts(
        sermons: SermonRepository, service: Service, sermon_id: int
    ) -> tuple[SermonRevision | None, list[str]]:
        revision = sermons.current_revision(sermon_id)
        included = ServiceRepository.included_part_refs(service)
        if revision is not None and revision.source_part_refs:
            return revision, list(revision.source_part_refs)
        return revision, included

    def private_download_context(session: Session, sermon_id: int) -> dict[str, Any]:
        sermons = SermonRepository(session)
        sermon = sermons.get(sermon_id)
        service = ServiceRepository(session).get(sermon.service_id)
        output = static_archive_share_config(config)
        _revision, refs = private_share_revision_parts(sermons, service, sermon_id)
        state = load_service_share(session, service.id)
        active = private_share_job(service.id)
        return {
            "sermon": sermon,
            "service": service,
            "private_share": state,
            "private_share_job": active,
            "private_share_available": (
                output is not None
                and bool(refs)
                and part_refs_may_have_video(service, refs)
                and service.purged_at is None
            ),
            "private_share_error": None,
            "human_bytes": human_bytes,
        }

    def private_download_response(
        request: Request,
        sermon_id: int,
        user: CurrentUser,
        *,
        error: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        with readers() as session:
            context = private_download_context(session, sermon_id)
        context["private_share_error"] = error
        return render(
            request, "_private_download.html", context, user=user, status_code=status_code
        )

    # --- health and auth -------------------------------------------------------------

    @app.get("/healthz")
    def healthz(session: DB) -> dict[str, Any]:
        idle_safe = False
        if config.idle_shutdown_minutes is not None:
            idle_safe = not idle_state(session.connection(), activity, started).busy
        return {"status": "ok", "idle_safe": idle_safe}

    @app.get("/source.tar.gz")
    def download_source() -> Response:
        """Serve the exact running source tree (AGPL-3.0 section 13), no login required."""
        if not tarball_path.is_file():
            return PlainTextResponse(
                "The source tarball is not available in this installation. "
                "Set the GEORG_SOURCE_TARBALL environment variable to the path of a "
                "source archive, or use the official container image, which ships one.",
                status_code=404,
            )
        return FileResponse(
            tarball_path,
            media_type="application/gzip",
            filename=f"georg-media-{__version__}-source.tar.gz",
        )

    @app.post("/keepalive", status_code=204)
    def keepalive(user: User) -> Response:
        if activity is not None:
            activity.touch(force=True)
        return Response(status_code=204)

    @app.get("/idle-status")
    def idle_status(user: User, session: DB) -> dict[str, Any]:
        minutes = config.idle_shutdown_minutes
        if minutes is None:
            return {"enabled": False, "busy": False, "seconds_left": None}
        state = idle_state(session.connection(), activity, started)
        left = state.remaining(timedelta(minutes=minutes), clock())
        return {"enabled": True, "busy": state.busy, "seconds_left": int(left.total_seconds())}

    def wordpress_login_redirect(request: Request, next: str | None = None) -> RedirectResponse:
        auth = config.wordpress_auth
        if auth is None or not auth.enabled:
            raise RuntimeError("WordPress sign-in is not configured")
        target = safe_next(next)
        base = config.review.base_url or str(request.base_url).rstrip("/")
        state = new_state()
        request.session[AUTH_STATE] = state
        return_url = base.rstrip("/") + "/login/callback"
        request.session["wordpress_login_next"] = target
        return _redirect(
            sign_in_url(auth.site_url, state=state, return_url=return_url, key_id=auth.key_id)
        )

    def login_context(next: str | None, error: str | None = None) -> dict[str, Any]:
        oidc = config.oidc_auth
        oidc_enabled = oidc is not None and oidc.enabled
        return {
            "next": safe_next(next),
            "error": error,
            "wordpress_enabled": config.wordpress_auth is not None
            and config.wordpress_auth.enabled,
            "oidc_enabled": oidc_enabled,
            "oidc_label": "Sign in with Georg"
            if oidc_enabled and oidc is not None and oidc.provider == "georg"
            else "Sign in with SSO",
        }

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str | None = None) -> Response:
        return render(request, "login.html", login_context(next))

    @app.get("/login/wordpress")
    def wordpress_login_start(request: Request, next: str | None = None) -> Response:
        if config.wordpress_auth is None or not config.wordpress_auth.enabled:
            return PlainTextResponse("WordPress sign-in is not configured.", status_code=400)
        return wordpress_login_redirect(request, next)

    @app.get("/login/callback", response_class=HTMLResponse)
    def wordpress_login_callback(request: Request, assertion: str | None = None) -> Response:
        auth = config.wordpress_auth
        if auth is None or not auth.enabled or not assertion:
            return PlainTextResponse(
                "WordPress sign-in is not configured or the assertion is missing.", status_code=400
            )
        try:
            version_id = auth.version_id
            parsed = verify_assertion(
                assertion,
                key_id=auth.key_id,
                secret=make_secret_resolver(readers)(auth.key),
                now=int(time.time()),
            )
            state = request.session.pop(AUTH_STATE, None)
            if not isinstance(state, str) or not hmac.compare_digest(state, parsed.state):
                raise ValueError("invalid login state")
            base = config.review.base_url or str(request.base_url).removesuffix("/login/callback")
            if parsed.return_url != base.rstrip("/") + "/login/callback" or not valid_return_url(
                parsed.return_url, base
            ):
                raise ValueError("invalid login return URL")
            if parsed.role == "none":
                return PlainTextResponse(
                    "Your WordPress account has no Georg access. "
                    "Ask a website administrator to grant access.",
                    status_code=403,
                )
            next_target = request.session.get("wordpress_login_next", "/")
            try:
                with sessions.begin() as writer:
                    # One-time use is recorded server-side: the same assertion cannot
                    # log in any other browser session either. Rows outlive their
                    # usefulness after the 60 s expiry, so old ones are purged here.
                    from georg.db.models import ConsumedAssertion

                    writer.execute(
                        delete(ConsumedAssertion).where(
                            ConsumedAssertion.consumed_at < utcnow() - timedelta(minutes=10)
                        )
                    )
                    writer.add(ConsumedAssertion(jti=parsed.jti[:64]))
                    writer.flush()
                    repo = UserRepository(writer)
                    existing = repo.by_external_id(str(parsed.wp_user_id))
                    if existing is None and parsed.email:
                        candidate = repo.by_email(parsed.email)
                        if candidate is not None and candidate.external_id is None:
                            existing = candidate
                    if existing is not None and existing.disabled_at is not None:
                        raise _AccountDisabled
                    local = repo.sync_external(
                        str(parsed.wp_user_id),
                        parsed.login,
                        parsed.role,
                        display_name=parsed.display_name,
                        email=parsed.email or None,
                    )
                    if version_id is not None:
                        from georg.db.wordpress_auth_store import WordPressAuthRepository

                        WordPressAuthRepository(writer).stamp_worked(version_id)
                    user_id = local.id
            except _AccountDisabled:
                return PlainTextResponse("This Georg account is disabled.", status_code=403)
            except IntegrityError:
                raise ValueError("assertion already used") from None
            log_in(request, user_id)
            request.session[AUTH_DISPLAY_NAME] = parsed.display_name
            request.session[AUTH_ROLE] = parsed.role
            request.session[AUTH_WP_USER] = parsed.wp_user_id
            request.session[AUTH_SITE] = auth.site_url
            request.session[AUTH_CHECKED] = int(time.time())
            return _redirect(safe_next(next_target if isinstance(next_target, str) else "/"))
        except ValueError as exc:
            return PlainTextResponse(str(exc), status_code=400)

    def _oidc_failure(message: str, status_code: int = 400) -> PlainTextResponse:
        response = PlainTextResponse(message, status_code=status_code)
        response.delete_cookie(OIDC_STATE_COOKIE, path="/")
        return response

    @app.get("/login/oidc")
    def oidc_login_start(request: Request, next: str | None = None) -> Response:
        auth = config.oidc_auth
        if auth is None or not auth.enabled or auth.issuer_url is None or auth.client_id is None:
            return PlainTextResponse("OIDC sign-in is not configured.", status_code=400)
        try:
            document = oidc_protocol.discovery(auth.issuer_url)
        except OidcError as exc:
            return PlainTextResponse(str(exc), status_code=502)
        base = config.review.base_url or str(request.base_url).rstrip("/")
        redirect_uri = base.rstrip("/") + "/login/oidc/callback"
        value = OidcState(
            state=new_state(),
            nonce=new_state(),
            code_verifier=new_pkce_verifier(),
            version_id=auth.version_id,
            next=safe_next(next),
        )
        location = oidc_protocol.authorization_url(
            document,
            client_id=auth.client_id,
            redirect_uri=redirect_uri,
            state=value.state,
            nonce=value.nonce,
            verifier=value.code_verifier,
        )
        response = _redirect(location)
        response.set_cookie(
            OIDC_STATE_COOKIE,
            pack_state(secret_key, value),
            max_age=600,
            httponly=True,
            secure=https_only,
            samesite="lax",
            path="/",
        )
        return response

    @app.get("/login/oidc/callback", response_class=HTMLResponse)
    def oidc_login_callback(
        request: Request,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> Response:
        auth = config.oidc_auth
        if auth is None or not auth.enabled or auth.issuer_url is None or auth.client_id is None:
            return _oidc_failure("OIDC sign-in is not configured.")
        packed = request.cookies.get(OIDC_STATE_COOKIE)
        if packed is None:
            return _oidc_failure("Sign-in attempt is invalid or has already been used; try again.")
        try:
            attempt = unpack_state(secret_key, packed)
            if error is not None:
                raise OidcError("The identity provider refused sign-in")
            if (
                not isinstance(state, str)
                or not hmac.compare_digest(state, attempt.state)
                or not code
            ):
                raise OidcError("Sign-in state does not match this browser; try again.")
            if attempt.version_id is None:
                raise OidcError("Sign-in attempt is invalid; try again.")
            with readers() as pinned_session:
                pinned = OidcAuthRepository(pinned_session).get_version(attempt.version_id)
            if pinned.issuer_url is None or pinned.client_id is None:
                raise OidcError("The OIDC configuration that started sign-in is incomplete")
            issuer_url = pinned.issuer_url
            client_id = pinned.client_id
            client_secret_ref = (
                oidc_auth_db_secret_ref(pinned.id)
                if pinned.client_secret_ref == DB_SECRET_PLACEHOLDER
                else pinned.client_secret_ref
            )
            org_id = pinned.org_id
            provider: str | None = pinned.provider
            if provider == "georg" and org_id is None:
                raise OidcError("Georg Platform sign-in requires a pinned organization")
            document = oidc_protocol.discovery(issuer_url)
            base = config.review.base_url or str(request.base_url).rstrip("/")
            redirect_uri = base.rstrip("/") + "/login/oidc/callback"
            secret = (
                make_secret_resolver(readers)(client_secret_ref)
                if client_secret_ref is not None
                else None
            )
            tokens = oidc_protocol.exchange_code(
                document,
                client_id=client_id,
                client_secret=secret,
                redirect_uri=redirect_uri,
                code=code,
                verifier=attempt.code_verifier,
            )
            id_token = tokens.get("id_token")
            if not isinstance(id_token, str) or not id_token:
                raise OidcError("OIDC token response did not include an ID token")
            identity = oidc_protocol.validate_id_token(
                document,
                id_token,
                issuer_url=issuer_url,
                client_id=client_id,
                nonce=attempt.nonce,
                org_id=org_id,
                provider=provider,
            )
            with sessions.begin() as writer:
                repo = UserRepository(writer)
                existing = repo.by_external_id(identity.external_id)
                if existing is None and identity.email and identity.email_verified:
                    candidate = repo.by_email(identity.email)
                    if candidate is not None and candidate.external_id is None:
                        existing = candidate
                if existing is not None and existing.disabled_at is not None:
                    raise _AccountDisabled
                local = repo.sync_external(
                    identity.external_id,
                    identity.username,
                    identity.role,
                    display_name=identity.display_name,
                    email=identity.email,
                    preserve_password=True,
                    link_by_email=identity.email_verified,
                )
                OidcAuthRepository(writer).stamp_worked(attempt.version_id)
                AuditRepository(writer).add(
                    local.id,
                    "auth.oidc_sign_in",
                    issuer_url,
                    {
                        "sub": identity.subject,
                        "version_id": attempt.version_id,
                        "org_id": identity.org_id,
                    },
                )
                user_id = local.id
        except _AccountDisabled:
            return _oidc_failure("This Georg account is disabled.", status_code=403)
        except (OidcError, ConfigError) as exc:
            message = str(exc)
            status = 403 if "role" in message or "organization" in message else 400
            return _oidc_failure(message, status_code=status)
        except Exception:
            return _oidc_failure("OIDC sign-in failed; try again.")
        log_in(request, user_id)
        request.session[OIDC_AUTH_METHOD_KEY] = OIDC_SESSION_METHOD
        request.session[AUTH_ROLE] = identity.role
        request.session[OIDC_SESSION_EXPIRES_AT] = int(time.time()) + OIDC_SESSION_TTL_SECONDS
        request.session[OIDC_SESSION_DISPLAY_NAME] = identity.display_name
        request.session[OIDC_SESSION_ISSUER] = issuer_url
        request.session[OIDC_SESSION_SUBJECT] = identity.subject
        request.session[OIDC_SESSION_ORG] = identity.org_id or ""
        response = _redirect(safe_next(attempt.next))
        response.delete_cookie(OIDC_STATE_COOKIE, path="/")
        return response

    @app.post("/login", response_class=HTMLResponse)
    def login(
        request: Request,
        session: DB,
        username: Annotated[str, Form()],
        password: Annotated[str, Form()],
        next: Annotated[str, Form()] = "/",
    ) -> Response:
        user = UserRepository(session).by_username(username.strip())
        if not verify_password(user.password_hash if user else None, password) or user is None:
            context = login_context(next, "Wrong username or password.")
            return render(request, "login.html", context, status_code=401)
        if user.disabled_at is not None:
            context = login_context(next, "This account is disabled.")
            return render(request, "login.html", context, status_code=403)
        user_id = user.id
        with sessions.begin() as writer:
            UserRepository(writer).record_login(user_id, utcnow())
        log_in(request, user_id)
        return _redirect(safe_next(next))

    @app.get("/login/local/{token}", response_class=HTMLResponse)
    def break_glass_login(request: Request, token: str) -> Response:
        """One-time break-glass link printed by `georg auth local-admin-link` on the server."""
        import hashlib

        from georg.db.models import LoginToken

        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with sessions.begin() as writer:
            row = writer.get(LoginToken, token_hash)
            if row is not None:
                writer.delete(row)
            if row is None or row.expires_at < utcnow():
                return PlainTextResponse(
                    "This login link is invalid or has expired.", status_code=403
                )
            user = UserRepository(writer).get(row.user_id)
            if user.disabled_at is not None or user.role != "admin":
                return PlainTextResponse(
                    "This login link is invalid or has expired.", status_code=403
                )
            user_id = user.id
            UserRepository(writer).record_login(user_id, utcnow())
        log_in(request, user_id)
        request.session[SESSION_BREAK_GLASS] = True
        return _redirect("/")

    @app.post("/logout")
    def logout(request: Request) -> Response:
        auth = config.wordpress_auth
        wp_user_id = request.session.get(AUTH_WP_USER)
        was_oidc = request.session.get(OIDC_AUTH_METHOD_KEY) == OIDC_SESSION_METHOD
        break_glass = bool(request.session.get(SESSION_BREAK_GLASS))
        base = config.review.base_url or str(request.base_url).rstrip("/")
        request.session.clear()
        if auth is not None and auth.enabled and isinstance(wp_user_id, int) and not break_glass:
            return _redirect(
                sign_out_url(
                    auth.site_url,
                    return_url=base.rstrip("/") + "/logged-out",
                    key_id=auth.key_id,
                    secret=make_secret_resolver(readers)(auth.key),
                    wp_user_id=wp_user_id,
                )
            )
        oidc = config.oidc_auth
        if (
            was_oidc
            and not break_glass
            and oidc is not None
            and oidc.enabled
            and oidc.issuer_url is not None
            and oidc.client_id is not None
        ):
            try:
                document = oidc_protocol.discovery(oidc.issuer_url)
                target = end_session_url(
                    document,
                    client_id=oidc.client_id,
                    post_logout_redirect_uri=base.rstrip("/") + "/login",
                )
            except OidcError:
                target = None
            if target is not None:
                return _redirect(target)
        return render(
            request,
            "logout.html",
            {"website_url": auth.site_url if auth and not was_oidc else None, "combined": False},
        )

    @app.get("/logged-out", response_class=HTMLResponse)
    def logged_out(request: Request) -> Response:
        return render(request, "logout.html", {"website_url": None, "combined": True})

    # --- services -----------------------------------------------------------------

    website_cache: dict[tuple[str, date, date], tuple[float, list[dict[str, Any]] | None]] = {}

    def website_sermons(target: OutputConfig, first: date, last: date) -> list[dict[str, Any]]:
        """The target's published sermons dated first..last, cached (failures too) for
        WEBSITE_CACHE_S so reloading a page doesn't ask the website again."""
        key = (target.name, first, last)
        now = time.monotonic()
        hit = website_cache.get(key)
        if hit is None or now - hit[0] >= WEBSITE_CACHE_S:
            for stale in [k for k, (t, _) in website_cache.items() if now - t >= WEBSITE_CACHE_S]:
                del website_cache[stale]
            posts: list[dict[str, Any]] | None
            try:
                lookup = getattr(
                    build_output(
                        target,
                        timezone=config.timezone,
                        resolver=make_secret_resolver(readers),
                        data_dir=config.data_dir,
                    ),
                    "sermons_between",
                    None,
                )
                posts = list(lookup(first, last)) if callable(lookup) else []
            except Exception:
                posts = None
            hit = website_cache[key] = (now, posts)
        if hit[1] is None:
            raise LookupError(f"{target.name}: sermon lookup failed")
        return hit[1]

    preacher_cache: dict[str, tuple[float, list[str]]] = {}

    def website_preachers() -> list[str]:
        """Preacher names from every wordpress target's site, cached (failures as no names)
        for WEBSITE_CACHE_S."""
        names: list[str] = []
        now = time.monotonic()
        for target in config.outputs:
            if target.type != "wordpress":
                continue
            hit = preacher_cache.get(target.name)
            if hit is None or now - hit[0] >= WEBSITE_CACHE_S:
                try:
                    lookup = getattr(
                        build_output(
                            target,
                            timezone=config.timezone,
                            resolver=make_secret_resolver(readers),
                        ),
                        "preacher_names",
                        None,
                    )
                    found = list(lookup()) if callable(lookup) else []
                except Exception:
                    found = []
                hit = preacher_cache[target.name] = (now, found)
            names += hit[1]
        return names

    def same_date_posts(session: Session, services: Sequence[Service]) -> dict[int, dict[str, Any]]:
        """Per service id: the posts the website already has on the sermon's date that
        aren't its own publication, and the targets whose lookup failed (never raised).
        One lookup per wordpress target covers every service's date."""
        targets = [o for o in config.outputs if o.type == "wordpress"]
        if not targets:
            return {}
        sermons = SermonRepository(session)
        pubs = PublicationRepository(session)
        days: dict[int, date] = {}
        own: dict[int, set[tuple[str, str | None]]] = {}
        for service in services:
            found = sermons.for_service(service.id)
            revision = sermons.current_revision(found[0].id) if found else None
            meta_day = sermons.metadata(revision).service_date if revision else None
            day = meta_day or service.service_date
            if day is None:
                continue
            days[service.id] = day
            own[service.id] = {
                (p.target_name, p.external_id) for s in found for p in pubs.for_sermon(s.id)
            }
        if not days:
            return {}
        first, last = min(days.values()), max(days.values())
        result: dict[int, dict[str, Any]] = {
            sid: {"date": day, "posts": [], "failed": []} for sid, day in days.items()
        }
        for target in targets:
            try:
                posts = website_sermons(target, first, last)
            except LookupError:
                for row in result.values():
                    row["failed"].append(target.name)
                continue
            for sid, day in days.items():
                result[sid]["posts"] += [
                    p
                    for p in posts
                    if p.get("date") == day.isoformat() and (target.name, p["id"]) not in own[sid]
                ]
        return result

    def statuses(session: Session, services: Sequence[Service]) -> dict[int, str]:
        sermons = SermonRepository(session)
        pubs = PublicationRepository(session)
        publishing = {j.payload.get("sermon_id") for j in active_jobs(PUBLISH)}
        configured = [o.name for o in config.outputs]
        failed = _failed_processing(queue.list())
        return {
            s.id: _service_status(s, sermons, pubs, configured, publishing, failed)
            for s in services
        }

    # --- dashboard ----------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, user: User, session: DB) -> HTMLResponse:
        found = ServiceRepository(session).newest_first()
        status = statuses(session, found)
        same_date = same_date_posts(session, found)
        local_zone = _configured_zone(config.timezone)
        local_today = utcnow().astimezone(local_zone).date()
        this_year = [
            s
            for s in found
            if _is_in_current_church_year(
                s.service_date or s.discovered_at.astimezone(local_zone).date(), local_today
            )
        ]
        published = session.scalars(
            select(Publication).where(Publication.status == "published")
        ).all()
        sermons_published = len({p.sermon_id for p in published})
        attention = [
            s
            for s in found
            if _needs_attention(status[s.id], same_date.get(s.id, {}).get("posts", []))
        ]
        attention_items = [
            {
                "service": s,
                "date": s.service_date or s.discovered_at.astimezone(local_zone).date(),
            }
            for s in attention
        ]
        recent = [
            {"service": svc, "status": status[svc.id]}
            for svc in sorted(
                found, key=lambda x: (x.service_date or date.min, x.id), reverse=True
            )[:5]
        ]
        last = next(
            iter(
                sorted(
                    (s for s in found if s.service_date),
                    key=lambda x: x.service_date or date.min,
                    reverse=True,
                )
            ),
            None,
        )
        running: list[dict[str, Any]] = []
        for job in [j for st in ACTIVE_STATUSES for j in queue.list(status=st)]:
            service = job_service(session, job)
            running.append(
                {
                    "kind": job.kind,
                    "status": job.status,
                    "title": (service.title or service.source_ref) if service else None,
                    "summary": service.status_summary if service and job.kind == PROCESS else None,
                    "attempts": job.attempts,
                    "id": job.id,
                }
            )
        context = {
            "services_this_year": len(this_year),
            "sermons_published": sermons_published,
            "attention": attention,
            "attention_items": attention_items,
            "status_of": status,
            "recent": recent,
            "last_service": last,
            "running": sorted(running, key=lambda r: r["id"], reverse=True),
            "health": health_data(config, queue) if user.is_admin else None,
            "human_bytes": human_bytes,
        }
        return render(request, "dashboard.html", context, user=user)

    @app.get("/services", response_class=HTMLResponse)
    def services(
        request: Request,
        user: User,
        session: DB,
        show_all: Annotated[bool, Query(alias="all")] = False,
        attention_only: Annotated[bool, Query(alias="attention")] = False,
    ) -> HTMLResponse:
        found = ServiceRepository(session).newest_first(None if attention_only else 200)
        status = statuses(session, found)
        same_date = same_date_posts(session, found)
        recent = utcnow() - timedelta(days=RECENT_DAYS)
        rows = []
        sermon_repo = SermonRepository(session)
        for service in found:
            posts = same_date.get(service.id, {}).get("posts", [])
            service_sermons = sermon_repo.for_service(service.id)
            row = {
                "service": service,
                "status": status[service.id],
                "same_date": posts,
                "sermons": service_sermons,
            }
            row["shown"] = service.discovered_at >= recent or _needs_attention(row["status"], posts)
            rows.append(row)
        if attention_only:
            visible = [r for r in rows if _needs_attention(r["status"], r["same_date"])]
        else:
            visible = rows if show_all else [r for r in rows if r["shown"]]
        context = {
            "rows": visible,
            "show_all": show_all,
            "attention_only": attention_only,
            "hidden": len(rows) - len([r for r in rows if r["shown"]]),
            "recent_days": RECENT_DAYS,
        }
        return render(request, "services.html", context, user=user)

    @app.get("/services/{service_id}", response_class=HTMLResponse)
    def service_page(request: Request, service_id: int, user: User, session: DB) -> Response:
        service = ServiceRepository(session).get(service_id)
        found = SermonRepository(session).for_service(service_id)
        if found and found[0].current_revision_id is not None:
            return _redirect(f"/sermons/{found[0].id}")
        context = {
            "service": service,
            "status": statuses(session, [service])[service.id],
            "same_date": same_date_posts(session, [service]).get(service.id),
            "retention_days": config.retention.days,
        }
        return render(request, "service.html", context, user=user)

    @app.post("/services/{service_id}/sermons")
    def add_service_sermon(request: Request, service_id: int, user: Editor) -> Response:
        try:
            with sessions.begin() as session:
                sermon = SermonRepository(session).create_additional(
                    service_id, author=f"user:{user.id}"
                )
                service = ServiceRepository(session).get(service_id)
                ActivityRepository(session).record(
                    "review",
                    f"{user.actor_name} added another sermon"
                    + (f" to {service.title}" if service.title else ""),
                    service_id=service_id,
                    detail={"sermon_id": sermon.id, "actor": user.actor_name},
                )
                sermon_id = sermon.id
        except RepositoryError as exc:
            if isinstance(exc, NotFoundError):
                raise
            _flash(request, str(exc), "error")
            return _redirect(f"/services/{service_id}")
        _flash(
            request, "Added another sermon. Adjust its boundaries, then review it independently."
        )
        return _redirect(f"/sermons/{sermon_id}")

    # --- sermon review ----------------------------------------------------------------

    def paused_notice(session: Session) -> str | None:
        """A flash message when the instance can't publish or discover: a frozen
        (exported) source never does either again, and an imported one waits for
        `georg resume`."""
        state = IdentityRepository(session).state()
        if state == "frozen":
            return "This instance was exported and is frozen; it cannot publish."
        if state == "paused":
            return "This instance is paused after import; run `georg resume` first."
        return None

    def publish_payload(
        session: Session,
        sermon_id: int,
        approver: str | None = None,
        revision_id: int | None = None,
    ) -> dict[str, Any] | None:
        """The publish job for an approval: every output. A website that already holds the
        sermon gets only the fields changed since it last accepted a revision, and refuses
        fields edited there (a conflict, resolved through "Update website…")."""
        payload: dict[str, Any] = {"sermon_id": sermon_id}
        if revision_id is None:
            revision = SermonRepository(session).current_revision(sermon_id)
            revision_id = revision.id if revision is not None else None
        if revision_id is not None:
            payload["revision_id"] = revision_id
        if approver:
            payload["approver"] = approver
        return payload

    def website_updates(session: Session, sermon_id: int) -> list[dict[str, Any]]:
        """Per website already holding the sermon: the fields an update would send, and
        those edited on the website since Georg wrote them, from the bridge's status
        route (falling back to a recorded conflict if the website can't be reached)."""
        pubs = PublicationRepository(session).for_sermon(sermon_id)
        held = _held_websites(config, pubs)
        updates = []
        for pub in pubs:
            if pub.target_name not in held:
                continue
            target = next(o for o in config.outputs if o.name == pub.target_name)
            edited = set(pub.conflict_fields or [])
            by, at = pub.conflict_by, pub.conflict_at
            failed = False
            try:
                site: Any = build_output(
                    target.model_copy(update={"options": {**target.options, "attempts": 1}}),
                    timezone=config.timezone,
                    resolver=make_secret_resolver(readers),
                    data_dir=config.data_dir,
                )
                request = pending_request(config, session, sermon_id, site, store=store)
                sending = site.fields_to_send(request) if request else frozenset()
                status = site.site_status(pub.publication_key, pub.published_at)
                labels = {f: site.field_label(f) for f in {*(sending or ()), *edited}}
                if status is not None:
                    edited = set(status["edited"])
                    by, at = status["modified_by"], status["modified_at"]
                    labels |= {f: site.field_label(f) for f in edited}
            except Exception:
                failed, sending, labels = True, set(pub.conflict_fields or []), {}
            fields = sorted(sending) if sending is not None else ["everything"]
            conflict = sorted(edited & set(fields)) or (
                sorted(edited) if pub.status == "conflict" else []
            )
            when = (
                [at.astimezone(ZoneInfo(config.timezone)).strftime("%b %-d, %Y %-I:%M %p")]
                if at
                else []
            )
            updates.append(
                {
                    "name": pub.target_name,
                    "fields": [(f, labels.get(f, f)) for f in fields],
                    "conflict": [(f, labels.get(f, f)) for f in conflict],
                    "note": "Content was edited on the website ("
                    + ", ".join([*when, *([f"by {by}"] if by else [])])
                    + ")",
                    "failed": failed,
                }
            )
        return updates

    def review_context(session: Session, sermon_id: int) -> dict[str, Any]:
        sermons = SermonRepository(session)
        sermon = sermons.get(sermon_id)
        revision = sermons.current_revision(sermon_id)
        if revision is None:
            raise NotFoundError(f"sermon {sermon_id} has no revision yet")
        service = ServiceRepository(session).get(sermon.service_id)
        boundaries = sermons.boundaries(revision)
        artifacts = ArtifactRepository(session).for_service(service.id)
        report = _load_report(store, artifacts)
        revision_part_refs = list(revision.source_part_refs)
        legacy_part_refs = [part.ref for part in service.parts]
        audio = _audio_files(artifacts, boundaries, report, revision_part_refs, legacy_part_refs)
        rendered = any(a.current for a in audio) or (
            revision.sermon_audio_artifact_id is not None
            and not any(a.artifact.meta.get("boundaries") for a in audio)
        )
        revisions = sermons.revisions(sermon_id)
        revision_ids = {r.id for r in revisions}
        renders = [j for j in active_jobs(RENDER) if j.payload.get("revision_id") in revision_ids]
        failed_render = next(
            (
                j
                for j in reversed(queue.list(status="failed"))
                if j.kind == RENDER and j.payload.get("revision_id") == revision.id
            ),
            None,
        )
        approvals = sermons.approvals(sermon_id)
        users = UserRepository(session)
        numbers = {r.id: r.number for r in revisions}
        publications = PublicationRepository(session).for_sermon(sermon_id)
        service_sermons = list(sermons.for_service(service.id))
        service_publications = [
            publication
            for sibling in service_sermons
            for publication in PublicationRepository(session).for_sermon(sibling.id)
        ]
        publishing = any(j.payload.get("sermon_id") == sermon_id for j in active_jobs(PUBLISH))
        service_process_jobs = process_jobs(service.id)
        active_process = next(
            (job for job in service_process_jobs if job.status in ACTIVE_STATUSES),
            None,
        )
        latest_process = service_process_jobs[-1] if service_process_jobs else None
        preview = _preview(artifacts, revision_part_refs, legacy_part_refs)
        cut_previews = _cut_previews(artifacts, boundaries, revision_part_refs, legacy_part_refs)
        videos = _video_files(artifacts, revision_part_refs, legacy_part_refs)
        seek = preview or next(
            (a for a in [*cut_previews, *audio] if a.name in ("service_preview", SEEK_RENDITION)),
            None,
        )
        if service.purged_at is not None:
            audio, preview, cut_previews, seek, videos = [], None, [], None, []

        metadata_extra = sermons.metadata(revision).extra
        reading_rows = _reading_rows(metadata_extra)
        readings_output_enabled = any(
            isinstance(output.options, dict)
            and output.options.get("video_mode") == "sermon_and_readings"
            and (
                output.type != "static_archive"
                or output.options.get("include_sermon_video") is True
            )
            for output in config.outputs
        )

        local_zone = _configured_zone(config.timezone)

        def format_file_modified(value: datetime | None) -> str:
            return _format_local_time(value, local_zone)

        return {
            "service": service,
            "parts": list(service.parts),
            "sermon": sermon,
            **private_download_context(session, sermon_id),
            "service_sermons": service_sermons,
            "revision": revision,
            "values": form_values(
                boundaries, sermons.metadata(revision), revision.transcript_markdown
            ),
            "boundary_fields": BOUNDARY_FIELDS,
            "audio": audio,
            "preview": preview,
            "cut_previews": cut_previews,
            "videos": videos,
            "reading_rows": reading_rows,
            "show_readings": readings_output_enabled or bool(reading_rows),
            "hidden": set(config.review.hidden_fields),
            "preachers": (
                PreacherChoices([], [])
                if "preacher" in config.review.hidden_fields
                else sermons.preacher_suggestions(
                    sermons.metadata(revision).service_date or service.service_date,
                    recent_days=config.review.preacher_recent_days,
                    seeds=[*config.review.preachers, *website_preachers()],
                    exclude_sermon_id=sermon_id,
                )
            ),
            "seek": seek,
            "rendered": rendered,
            "rendering": bool(renders),
            "failed_render": failed_render,
            "report": report,
            "revisions": list(reversed(revisions)),
            "approved_ids": {a.revision_id for a in approvals},
            "approval": sermons.current_approval(sermon_id),
            "status": statuses(session, [service])[service.id],
            "outputs": _output_states(
                [o.name for o in config.outputs], publications, revision.id, publishing
            ),
            "revision_numbers": numbers,
            "published_once": any(p.published_revision_id for p in publications),
            "author_name": lambda author: _author_name(users, author),
            "publishing": publishing,
            "purged": service.purged_at,
            "can_reprocess": _can_reprocess(service, service_publications),
            "reprocessing": active_process is not None,
            "failed_process": (
                latest_process
                if latest_process is not None and latest_process.status == "failed"
                else None
            ),
            "process_succeeded": (
                latest_process is not None and latest_process.status == "succeeded"
            ),
            "retention_days": config.retention.days,
            "human_bytes": human_bytes,
            "format_file_modified": format_file_modified,
            "current_source_part_refs": ServiceRepository.included_part_refs(service),
            "errors": [],
            "feedback": [],
            "polled": False,
            "title_repeats_occasion": title_repeats_occasion,
        }

    @app.get("/sermons/{sermon_id}", response_class=HTMLResponse)
    def review(request: Request, sermon_id: int, user: User, session: DB) -> HTMLResponse:
        context = review_context(session, sermon_id)
        context["same_date"] = same_date_posts(session, [context["service"]]).get(
            context["service"].id
        )
        context["website_updates"] = website_updates(session, sermon_id)
        return render(request, "review.html", context, user=user)

    @app.get("/sermons/{sermon_id}/render-status", response_class=HTMLResponse)
    def render_status(request: Request, sermon_id: int, user: User, session: DB) -> HTMLResponse:
        context = {**review_context(session, sermon_id), "polled": True}
        return render(request, "_render_status.html", context, user=user)

    @app.get("/sermons/{sermon_id}/publish-status", response_class=HTMLResponse)
    def publish_status(request: Request, sermon_id: int, user: User, session: DB) -> HTMLResponse:
        context = review_context(session, sermon_id)
        return render(request, "_publish_status.html", context, user=user)

    @app.get("/sermons/{sermon_id}/reprocess-status", response_class=HTMLResponse)
    def reprocess_status(request: Request, sermon_id: int, user: User, session: DB) -> HTMLResponse:
        context = {**review_context(session, sermon_id), "polled": True}
        return render(request, "_reprocess_status.html", context, user=user)

    @app.get("/sermons/{sermon_id}/private-download-status", response_class=HTMLResponse)
    def private_download_status(
        request: Request, sermon_id: int, user: User, session: DB
    ) -> HTMLResponse:
        context = private_download_context(session, sermon_id)
        return render(request, "_private_download.html", context, user=user)

    @app.post("/sermons/{sermon_id}/private-download", response_class=HTMLResponse)
    def create_private_download(
        request: Request,
        sermon_id: int,
        user: Editor,
        profile: Annotated[str, Form()] = "compact",
    ) -> Response:
        htmx = _htmx(request)
        if profile not in SERVICE_SHARE_PROFILES:
            if htmx:
                return private_download_response(
                    request, sermon_id, user, error="Choose a valid video profile.", status_code=400
                )
            _flash(request, "Choose a valid video profile.", "error")
            return _redirect(f"/sermons/{sermon_id}")
        with readers() as session:
            sermon = SermonRepository(session).get(sermon_id)
            service_id = sermon.service_id
            service = ServiceRepository(session).get(service_id)
            output = static_archive_share_config(config)
            if output is None or service.purged_at is not None:
                raise NotFoundError("private service downloads are not available here")
            revision, refs = private_share_revision_parts(
                SermonRepository(session), service, sermon_id
            )
            if revision is None:
                raise NotFoundError(f"sermon {sermon_id} has no revision yet")
            if not refs:
                raise NotFoundError("this service has no included recording parts")
            if not part_refs_may_have_video(service, refs):
                raise NotFoundError("this service has no video recording")
            revision_id = revision.id
            output_name = output.name
            existing_share = load_service_share(session, service_id)
        if private_share_job(service_id) is not None:
            if htmx:
                return private_download_response(request, sermon_id, user)
            _flash(request, "The private download link is already being created.")
            return _redirect(f"/sermons/{sermon_id}")

        state = new_pending_share_state(
            output_name=output_name,
            output_version_id=output.version_id,
            profile=profile,
            created_by=user.actor_name,
            created_at=utcnow(),
        )
        if existing_share is not None:
            # A replacement must not strand the old object if generation fails.
            state["output_name"] = existing_share.get("output_name", output_name)
            state["output_version_id"] = existing_share.get("output_version_id")
            state["key"] = existing_share.get("key")
            state["url"] = existing_share.get("url")
        payload = {
            "service_id": service_id,
            "sermon_id": sermon_id,
            "revision_id": revision_id,
            "output_name": output_name,
            "output_version_id": output.version_id,
            "profile": profile,
            "created_at": state["created_at"],
            "created_by_id": user.id,
        }
        with sessions.begin() as session:
            job_id = queue.enqueue_unless_active_in_transaction(
                session.connection(),
                PRIVATE_SERVICE_SHARE,
                payload,
                match_payload={"service_id": service_id},
            )
            if job_id is not None:
                save_service_share(session, service_id, state, user.id)
        if job_id is None:
            if htmx:
                return private_download_response(request, sermon_id, user)
            _flash(request, "The private download link is already being created.")
            return _redirect(f"/sermons/{sermon_id}")
        if htmx:
            return private_download_response(request, sermon_id, user)
        _flash(request, "The private service download link is being created.")
        return _redirect(f"/sermons/{sermon_id}")

    @app.post("/sermons/{sermon_id}/private-download/revoke", response_class=HTMLResponse)
    def revoke_private_download(request: Request, sermon_id: int, user: Editor) -> Response:
        htmx = _htmx(request)
        with readers() as session:
            service_id = SermonRepository(session).get(sermon_id).service_id
        try:
            revoke_private_service_share(config, sessions, service_id)
        except Exception as exc:
            message = f"Could not revoke the private download link: {exc}"
            if htmx:
                return private_download_response(
                    request, sermon_id, user, error=message, status_code=500
                )
            _flash(request, message, "error")
            return _redirect(f"/sermons/{sermon_id}")
        if htmx:
            return private_download_response(request, sermon_id, user)
        _flash(request, "Private service download link revoked.")
        return _redirect(f"/sermons/{sermon_id}")

    def review_update(
        request: Request,
        sermon_id: int,
        user: CurrentUser,
        feedback: list[list[str]],
        *,
        saved: bool = False,
        refresh: bool = False,
    ) -> HTMLResponse:
        """The HTMX in-place answer to a save/approve/publish POST: the feedback region
        as the swap target, with out-of-band refreshes of everything the action changed.
        Errors and no-ops refresh nothing beyond the feedback: swapping in fresh revision
        state while the editor's fields still show the old revision would let a retry
        approve or overwrite content the reviewer never saw."""
        if not refresh:
            return render(
                request,
                "_review_feedback.html",
                {"feedback": feedback, "feedback_saved": saved},
                user=user,
            )
        with readers() as session:
            context = review_context(session, sermon_id)
            context["website_updates"] = website_updates(session, sermon_id)
        context["feedback"] = feedback
        context["feedback_saved"] = saved
        return render(request, "_review_update.html", context, user=user)

    @app.post("/sermons/{sermon_id}/revisions", response_class=HTMLResponse)
    async def save(request: Request, sermon_id: int, user: Editor) -> Response:
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        return await run_in_threadpool(lambda: _save(request, sermon_id, user, form))

    def _save(
        request: Request, sermon_id: int, user: CurrentUser, form: dict[str, str]
    ) -> Response:
        htmx = _htmx(request)
        with sessions.begin() as session:
            sermons = SermonRepository(session)
            current = sermons.current_revision(sermon_id)
            if current is None:
                raise NotFoundError(f"sermon {sermon_id} has no revision yet")
            errors: list[str] = []
            if form.get("base_revision_id") != str(current.id):
                errors = [
                    f"Revision {current.number} was saved while you were editing; "
                    "your changes were not saved. Copy them and reload the page."
                ]
            else:
                try:
                    edit = parse_edit(
                        form,
                        sermons.boundaries(current),
                        sermons.metadata(current),
                        current.transcript_markdown,
                        hidden=config.review.hidden_fields,
                    )
                except FormError as exc:
                    errors = exc.errors
            if not errors and edit.changed:
                revision = _add_user_revision(sermons, sermon_id, current, edit, user)
                number, revision_id = revision.number, revision.id
        if errors:
            if htmx:
                return review_update(request, sermon_id, user, [["error", e] for e in errors])
            with readers() as session:
                context = review_context(session, sermon_id)
            context["values"] = {**context["values"], **form}
            if any(key.startswith("reading_") for key in form):
                context["reading_rows"] = reading_rows_for_display(form)
                context["show_readings"] = True
            context["errors"] = errors
            return render(request, "review.html", context, user=user, status_code=400)
        if not edit.changed:
            if htmx:
                return review_update(request, sermon_id, user, [["info", "No changes to save."]])
            _flash(request, "No changes to save.")
            return _redirect(f"/sermons/{sermon_id}")
        readings_changed = VIDEO_READINGS_ORIGIN in edit.changed
        if edit.boundaries_changed or readings_changed:
            queue.enqueue(RENDER, {"revision_id": revision_id})
            if edit.boundaries_changed:
                rendering = "audio and video" if readings_changed else "audio"
            else:
                rendering = "video"
            message = f"Saved revision {number}. The {rendering} is being re-rendered."
        else:
            message = f"Saved revision {number}."
        if htmx:
            return review_update(
                request, sermon_id, user, [["info", message]], saved=True, refresh=True
            )
        _flash(request, message)
        return _redirect(f"/sermons/{sermon_id}")

    @app.post("/sermons/{sermon_id}/revisions/{revision_id}/restore")
    def restore(request: Request, sermon_id: int, revision_id: int, user: Editor) -> Response:
        try:
            with sessions.begin() as session:
                sermons = SermonRepository(session)
                old = sermons.revision(revision_id)
                current = sermons.current_revision(sermon_id)
                if old.sermon_id != sermon_id or current is None:
                    raise NotFoundError(f"revision {revision_id} not found for sermon {sermon_id}")
                moved = sermons.boundaries(old) != sermons.boundaries(current)
                new = sermons.restore(revision_id, author=f"user:{user.id}")
                message = f"Restored revision {old.number} as revision {new.number}."
                new_id = new.id
        except RepositoryError as exc:
            if isinstance(exc, NotFoundError):
                raise
            _flash(request, str(exc), "error")
            return _redirect(f"/sermons/{sermon_id}")
        if moved:
            queue.enqueue(RENDER, {"revision_id": new_id})
            message += " The audio is being re-rendered."
        _flash(request, message)
        return _redirect(f"/sermons/{sermon_id}")

    @app.post("/sermons/{sermon_id}/approve")
    def approve(
        request: Request,
        sermon_id: int,
        user: Editor,
        revision_id: Annotated[int, Form()],
        note: Annotated[str, Form()] = "",
    ) -> Response:
        htmx = _htmx(request)
        try:
            with sessions.begin() as session:
                blocked = paused_notice(session)
                if blocked is not None:
                    if htmx:
                        return review_update(request, sermon_id, user, [["error", blocked]])
                    _flash(request, blocked, "error")
                    return _redirect(f"/sermons/{sermon_id}#publish-status")
                sermons = SermonRepository(session)
                if sermons.revision(revision_id).sermon_id != sermon_id:
                    raise NotFoundError(f"revision {revision_id} not found")
                sermons.approve(revision_id, approved_by=user.id, note=note.strip() or None)
                number = sermons.revision(revision_id).number
                sermon = sermons.get(sermon_id)
                service = ServiceRepository(session).get(sermon.service_id)
                ActivityRepository(session).record(
                    "review",
                    f"{user.actor_name} approved revision {number}"
                    + (f" of {service.title}" if service.title else ""),
                    service_id=sermon.service_id,
                    detail={
                        "sermon_id": sermon_id,
                        "revision_id": revision_id,
                        "approver": user.actor_name,
                    },
                )
                payload = publish_payload(
                    session, sermon_id, approver=user.actor_name, revision_id=revision_id
                )
        except NotCurrentRevisionError:
            message = "A newer revision exists; review it before approving."
            if htmx:
                return review_update(request, sermon_id, user, [["error", message]])
            _flash(request, message, "error")
            return _redirect(f"/sermons/{sermon_id}#publish-status")
        if payload:
            queue.enqueue(PUBLISH, payload)
        message = f"Approved revision {number}."
        if htmx:
            return review_update(request, sermon_id, user, [["info", message]], refresh=True)
        _flash(request, message)
        return _redirect(f"/sermons/{sermon_id}#publish-status")

    @app.post("/sermons/{sermon_id}/reprocess")
    def reprocess(
        request: Request,
        sermon_id: int,
        user: Editor,
        included_part_ids: Annotated[list[int] | None, Form()] = None,
        manage_parts: Annotated[bool, Form()] = False,
    ) -> Response:
        if user.role != "admin":
            return PlainTextResponse("Reprocessing needs an admin.", status_code=403)
        enqueued = False
        with sessions.begin() as write_session:
            sermon = SermonRepository(write_session).get(sermon_id)
            service = ServiceRepository(write_session).get(sermon.service_id)
            if not _can_reprocess(
                service, PublicationRepository(write_session).for_sermon(sermon_id)
            ):
                _flash(
                    request,
                    "This sermon is published; reprocessing would replace it.",
                    "error",
                )
                return _redirect(f"/sermons/{sermon_id}")
            if manage_parts:
                selected = set(included_part_ids or [])
                parts = list(service.parts)
                if not selected.intersection(part.id for part in parts):
                    _flash(request, "Select at least one recording part to include.", "error")
                    return _redirect(f"/sermons/{sermon_id}")
                for part in parts:
                    part.included = part.id in selected
                ActivityRepository(write_session).record(
                    "review",
                    f"{user.actor_name} selected recording parts for reprocessing"
                    + (f" of {service.title}" if service.title else ""),
                    service_id=service.id,
                    detail={
                        "sermon_id": sermon_id,
                        "actor": user.actor_name,
                        "included_parts": [part.name for part in parts if part.included],
                        "excluded_parts": [part.name for part in parts if not part.included],
                    },
                )
            service_id = service.id
            job_id = queue.enqueue_unless_active_in_transaction(
                write_session.connection(),
                PROCESS,
                {"service_id": service_id, "reprocess": True},
                match_payload={"service_id": service_id},
            )
            enqueued = job_id is not None
            if not enqueued:
                write_session.rollback()
        if manage_parts:
            message = "Selected recording parts saved; reprocessing queued."
        else:
            message = "Reprocessing queued; the fresh proposal will become the current revision."
        if not enqueued:
            _flash(request, "Reprocessing is already queued or running for this service.")
        else:
            _flash(request, message)
        return _redirect(f"/sermons/{sermon_id}")

    @app.post("/sermons/{sermon_id}/publish")
    def publish(
        request: Request,
        sermon_id: int,
        user: Editor,
        session: DB,
        website: Annotated[str, Form()] = "",
        decision: Annotated[str, Form()] = "",
        fields: Annotated[list[str] | None, Form()] = None,
        confirm: Annotated[str, Form()] = "",
    ) -> Response:
        """Publish again, or (with `website`) update a website that already holds the
        sermon, skipping or overwriting `fields` edited there if the reviewer decided so."""
        htmx = _htmx(request)

        def refused(message: str) -> Response:
            if htmx:
                return review_update(request, sermon_id, user, [["error", message]])
            _flash(request, message, "error")
            return _redirect(f"/sermons/{sermon_id}#publish-status")

        payload: dict[str, Any] | None
        if (blocked := paused_notice(session)) is not None:
            return refused(blocked)
        sermons = SermonRepository(session)
        current = sermons.current_revision(sermon_id)
        if current is None or not sermons.is_approved(sermon_id):
            return refused("Approve the current revision before publishing.")
        if not website:
            payload = publish_payload(
                session, sermon_id, approver=user.actor_name, revision_id=current.id
            )
        elif website not in {o.name for o in config.outputs if o.type == "wordpress"}:
            raise NotFoundError(f"no website output {website!r}")
        elif decision == "overwrite" and confirm != "yes":
            return refused("Confirm that the website's edits may be overwritten.")
        else:
            payload = {
                "sermon_id": sermon_id,
                "revision_id": current.id,
                "targets": [website],
                "approver": user.actor_name,
            }
            if decision in ("skip", "overwrite") and fields:
                payload[decision] = sorted(set(fields))
        if payload:
            queue.enqueue(PUBLISH, payload)
        if htmx:
            return review_update(
                request, sermon_id, user, [["info", "Publish queued."]], refresh=True
            )
        return _redirect(f"/sermons/{sermon_id}#publish-status")

    # --- artifacts --------------------------------------------------------------------

    @app.get("/artifacts/{artifact_id}")
    def artifact(artifact_id: int, user: User, session: DB) -> Response:
        row = ArtifactRepository(session).get(artifact_id)
        try:
            path = store.path(row.sha256)
        except ArtifactNotFoundError:
            return PlainTextResponse("artifact file missing from the store", status_code=404)
        name = str(row.meta.get("name") or f"artifact-{row.id}")
        suffix = {"audio/mpeg": ".mp3", "application/json": ".json"}.get(row.mime, "")
        return FileResponse(
            path,
            media_type=row.mime,
            filename=name + suffix,
            content_disposition_type="inline",
            headers={"Cache-Control": "private, max-age=86400, immutable"},
        )

    # --- activity ---------------------------------------------------------------------

    JOB_LABELS: Final = {
        "process": "Processing",
        "render": "Rendering audio",
        "publish": "Publishing",
        "discover": "Checking for new recordings",
        "cleanup": "Retention cleanup",
        "notify": "Sending review email",
    }

    def job_service(session: Session, job: JobInfo) -> Service | None:
        """The service a job works on, from its service, sermon or revision payload id."""
        service_id = job.payload.get("service_id")
        sermons = SermonRepository(session)
        if not isinstance(service_id, int):
            try:
                if isinstance(job.payload.get("sermon_id"), int):
                    service_id = sermons.get(job.payload["sermon_id"]).service_id
                elif isinstance(job.payload.get("revision_id"), int):
                    revision = sermons.revision(job.payload["revision_id"])
                    service_id = sermons.get(revision.sermon_id).service_id
            except NotFoundError:
                return None
        if not isinstance(service_id, int):
            return None
        try:
            return ServiceRepository(session).get(service_id)
        except NotFoundError:
            return None

    def job_label(session: Session, job: JobInfo) -> str:
        """The friendly one-liner for a job, e.g. "Processing — Baptism of Our Lord"."""
        label = JOB_LABELS.get(job.kind, job.kind)
        service = job_service(session, job)
        if service is not None:
            label += f" — {service.title or service.source_ref}"
        return label

    def jobs_context(session: Session) -> dict[str, Any]:
        jobs = [j for s in (*ACTIVE_STATUSES, "failed") for j in queue.list(status=s)]
        jobs.sort(key=lambda j: j.id, reverse=True)
        return {
            "jobs": [{"job": j, "label": job_label(session, j)} for j in jobs],
            "discovering": bool(active_jobs(DISCOVER)),
        }

    ACTIVITY_KINDS: Final = (
        "discovery",
        "processing",
        "publish",
        "review",
        "jobs",
        "retention",
        "settings",
        "users",
        "account",
    )

    def audit_kind(action: str) -> str:
        if action.startswith("settings.") or action.startswith("check."):
            return "settings"
        if action.startswith("user."):
            return "users"
        if action.startswith("account."):
            return "account"
        if action.startswith("service.purge"):
            return "retention"
        return "settings"

    def audit_message(action: str, target: str | None, user_name: str) -> str:
        target = target or ""
        messages = {
            "user.add": f"User added: {target}",
            "user.role": f"Role changed for {target}",
            "user.disable": f"User disabled: {target}",
            "user.enable": f"User enabled: {target}",
            "user.email": f"Email changed for {target}",
            "user.password_reset": f"Password reset for {target}",
            "settings.change": f"Setting changed: {target}",
            "settings.revert": f"Setting reverted: {target}",
            "check.run": f"Connection test run: {target}",
            "module.create": f"Input/output added: {target}",
            "module.update": f"Input/output updated: {target}",
            "module.enable": f"Input/output enabled: {target}",
            "module.disable": f"Input/output disabled: {target}",
            "module.remove": f"Input/output removed: {target}",
            "module.restore": f"Input/output restored: {target}",
            "module.test": f"Input/output connection test: {target}",
            "account.password": f"{user_name} changed their password",
            "account.email": f"{user_name} changed their email",
            "service.purge": f"Files removed by retention cleanup: {target}",
        }
        return messages.get(action, f"{action} {target}".strip())

    def activity_events(
        session: Session,
        kind: str | None,
        errors_only: bool,
        limit: int = 200,
        *,
        include_audit: bool = False,
    ) -> list[dict[str, Any]]:
        kinds = [kind] if kind else None
        events = ActivityRepository(session).recent(limit, kinds=kinds, errors_only=errors_only)
        rows: list[dict[str, Any]] = [
            {
                "at": e.at,
                "kind": e.kind,
                "level": e.level,
                "message": e.message,
                "detail": e.detail,
                "service_id": e.service_id,
            }
            for e in events
        ]
        if include_audit:
            # Audit entries cover who changed accounts and settings; they stay admin-only
            # like the old Admin page. Scan well past `limit` so a kind filter still finds
            # matches buried under unrelated entries.
            names = {u.id: u.username for u in UserRepository(session).all()}
            matched = 0
            for entry in AuditRepository(session).recent(2000):
                if matched >= limit:
                    break
                entry_kind = audit_kind(entry.action)
                if kind and entry_kind != kind:
                    continue
                if errors_only:
                    continue
                matched += 1
                user_name = names.get(entry.user_id, "?") if entry.user_id is not None else "system"
                rows.append(
                    {
                        "at": entry.at,
                        "kind": entry_kind,
                        "level": "info",
                        "message": audit_message(entry.action, entry.target, user_name),
                        "detail": {"by": user_name, **entry.detail},
                        "service_id": None,
                    }
                )
        rows.sort(key=lambda r: r["at"], reverse=True)
        return rows[:limit]

    @app.get("/activity", response_class=HTMLResponse)
    def activity_page(
        request: Request,
        user: User,
        session: DB,
        kind: Annotated[str | None, Query()] = None,
        errors: Annotated[bool, Query()] = False,
    ) -> HTMLResponse:
        if kind not in ACTIVITY_KINDS:
            kind = None
        context = {
            **jobs_context(session),
            "events": activity_events(session, kind, errors, include_audit=user.is_admin),
            "kinds": ACTIVITY_KINDS,
            "kind": kind,
            "errors_only": errors,
        }
        return render(request, "activity.html", context, user=user)

    @app.get("/activity/queue", response_class=HTMLResponse)
    def activity_queue(request: Request, user: User, session: DB) -> HTMLResponse:
        return render(request, "_jobs_table.html", jobs_context(session), user=user)

    @app.post("/activity/discover")
    def check_recordings(request: Request, user: Editor, session: DB) -> Response:
        if (blocked := paused_notice(session)) is not None:
            _flash(request, blocked, "error")
        elif active_jobs(DISCOVER):
            _flash(request, "A check for new recordings is already queued.")
        else:
            queue.enqueue(DISCOVER, {})
            _flash(request, "Checking for new recordings; new services appear when found.")
        return _redirect("/activity")

    admin.register(
        app,
        admin.AdminDeps(
            config,
            file_config,
            sessions,
            readers,
            queue,
            render,
            _redirect,
            _flash,
            force_reload_runtime_config,
            marq_transport,
        ),
        current_user,
    )
    return app


def _add_user_revision(
    sermons: SermonRepository,
    sermon_id: int,
    current: SermonRevision,
    edit: ReviewEdit,
    user: CurrentUser,
) -> SermonRevision:
    origins = {**current.field_origins, **dict.fromkeys(edit.changed, "user")}
    return sermons.add_revision(
        sermon_id,
        author=f"user:{user.id}",
        boundaries=edit.boundaries,
        metadata=edit.metadata,
        transcript_markdown=edit.transcript,
        field_origins=origins,
        sermon_audio_artifact_id=None
        if edit.boundaries_changed
        else current.sermon_audio_artifact_id,
    )


def _sermon_status(
    sermon_id: int,
    sermons: SermonRepository,
    pubs: PublicationRepository,
    configured: list[str],
    publishing: set[Any],
) -> str:
    approval = sermons.current_approval(sermon_id)
    if approval is None:
        return "Edited since approval" if sermons.approvals(sermon_id) else "Needs review"
    approved = approval.revision_id
    states = [
        s
        for s in _output_states(
            configured, pubs.for_sermon(sermon_id), approved, sermon_id in publishing
        )
        if s.name in configured
    ]
    failed = [s.name for s in states if s.status == "failed"]
    if failed:
        return f"Publish failed ({', '.join(failed)})"
    if any(s.status == "conflict" for s in states):
        return CONFLICT_STATUS
    if states and all(
        s.status == "published" and s.publication and s.publication.revision_id == approved
        for s in states
    ):
        return "Published"
    if any(
        s.status == "publishing"
        or (s.publication and s.publication.status in ("pending", "publishing"))
        for s in states
    ):
        return "Publishing"
    published_count = sum(
        1
        for s in states
        if s.status == "published" and s.publication and s.publication.revision_id == approved
    )
    if len(states) > 1 and 0 < published_count < len(states):
        return f"Published ({published_count}/{len(states)})"
    return "Approved"


def _status_rank(status: str) -> int:
    if status == "Processing failed":
        return 0
    if status.startswith("Publish failed"):
        return 1
    if status == CONFLICT_STATUS:
        return 2
    if status == "Edited since approval":
        return 3
    if status == "Needs review":
        return 4
    if status == "Publishing":
        return 5
    if status == "Approved":
        return 6
    if status.startswith("Published"):
        return 7
    return 8


def _service_status(
    service: Service,
    sermons: SermonRepository,
    pubs: PublicationRepository,
    configured: list[str],
    publishing: set[Any],
    failed_processing: Collection[int] = (),
) -> str:
    """One live status line for a service, reflecting the sermon most needing work."""
    found = sermons.for_service(service.id)
    current = [sermon for sermon in found if sermon.current_revision_id is not None]
    if not current:
        if service.id in failed_processing:
            return "Processing failed"
        return service.status_summary or "processing"
    statuses = [
        _sermon_status(sermon.id, sermons, pubs, configured, publishing) for sermon in current
    ]
    if len(statuses) == 1:
        return statuses[0]
    return min(statuses, key=_status_rank)


def _can_reprocess(service: Service, publications: Sequence[Publication]) -> bool:
    """Published sermons are reprocessed only after retention removed their files; the
    new revision then updates the existing publications on approval."""
    return service.purged_at is not None or not publications


def _failed_processing(jobs: Sequence[JobInfo]) -> set[int]:
    """Services whose latest process job failed for good."""
    latest: dict[int, str] = {}
    for job in sorted(jobs, key=lambda j: j.id):
        service_id = job.payload.get("service_id")
        if job.kind == PROCESS and isinstance(service_id, int):
            latest[service_id] = job.status
    return {service_id for service_id, status in latest.items() if status == "failed"}


def _format_local_time(value: datetime | None, zone: ZoneInfo) -> str:
    if value is None:
        return "—"
    return value.astimezone(zone).strftime("%b %-d, %Y %-I:%M %p")


def _configured_zone(timezone: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _first_sunday_in_advent(year: int) -> date:
    """Return Advent 1, the fourth Sunday before Christmas Day."""
    christmas = date(year, 12, 25)
    sunday_before_christmas = christmas - timedelta(days=christmas.weekday() + 1)
    return sunday_before_christmas - timedelta(days=21)


def _church_year_start(today: date) -> date:
    """Return the Advent 1 date for the church year containing ``today``."""
    year = today.year
    start = _first_sunday_in_advent(year)
    return start if today >= start else _first_sunday_in_advent(year - 1)


def _is_in_current_church_year(service_day: date, today: date) -> bool:
    return _church_year_start(today) <= service_day <= today


def _needs_attention(status: str, same_date_posts: Sequence[object]) -> bool:
    """Whether the Services list keeps showing a service after RECENT_DAYS. A sermon
    already on the website from outside Georg doesn't need reviewing here."""
    if status == "Needs review" and same_date_posts:
        return False
    return status.startswith(ATTENTION_STATUSES)


def _author_name(users: UserRepository, author: str) -> str:
    if not author.startswith("user:"):
        return author
    try:
        return users.get(int(author.removeprefix("user:"))).username
    except (NotFoundError, ValueError):
        return author


def _load_report(store: LocalStore, artifacts: Any) -> dict[str, Any] | None:
    """The newest boundary proposal report (report.json), if readable."""
    reports = [a for a in artifacts if a.kind == "boundary_proposal"]
    if not reports:
        return None
    try:
        data = json.loads(store.path(reports[-1].sha256).read_text(encoding="utf-8"))
    except (ArtifactNotFoundError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _is_video_artifact(artifact: Any) -> bool:
    return (
        artifact.mime == "video/mp4"
        or artifact.meta.get("media_type") == "video/mp4"
        or str(artifact.storage_key).endswith(".mp4")
    )


def _audio_files(
    artifacts: Any,
    boundaries: ServiceBoundaries,
    report: dict[str, Any] | None,
    source_part_refs: Sequence[str],
    legacy_part_refs: Sequence[str],
) -> list[AudioFile]:
    """One file per rendition name: cut at the current boundaries if any, else the newest.

    A service-span rendition starts at its cut's service start, taken from the
    artifact's `boundaries` meta or, for older artifacts, from the report.
    """
    key = _bounds_key(boundaries)
    report_start = None
    if report and isinstance(report.get("boundaries"), dict):
        value = report["boundaries"].get("service_start_ms")
        report_start = value if isinstance(value, int) else None
    chosen: dict[str, AudioFile] = {}
    for a in artifacts:
        if (
            a.kind not in AUDIO_KINDS
            or _is_video_artifact(a)
            or a.meta.get("name") == PREVIEW_RENDITION
            or not artifact_matches_source_parts(a, source_part_refs, legacy_part_refs)
        ):
            continue
        if a.meta.get("name") in CUT_PREVIEW_LABELS:
            continue
        name = str(a.meta.get("name") or a.kind)
        cut = a.meta.get("boundaries")
        current = cut == key
        origin = cut[0] if isinstance(cut, list) and cut else report_start
        if a.kind == "sermon_audio":
            origin = cut[1] if isinstance(cut, list) and len(cut) > 1 else None
        previous = chosen.get(name)
        if previous is None or current or not previous.current:
            chosen[name] = AudioFile(a, name, origin, current)
    return sorted(chosen.values(), key=lambda f: (f.artifact.kind != "sermon_audio", f.name))


@dataclass(frozen=True)
class OutputState:
    name: str
    status: str
    label: str
    publication: Publication | None


def _held_websites(config: GeorgConfig, publications: Sequence[Publication]) -> set[str]:
    """Website outputs that already hold some revision of the sermon (or wait for a
    decision on one): they get only changed fields, and "Update website…" on the review page."""
    websites = {o.name for o in config.outputs if o.type == "wordpress"}
    return {
        p.target_name
        for p in publications
        if p.target_name in websites and (p.published_revision_id or p.status == "conflict")
    }


def _output_states(
    configured: list[str],
    publications: Sequence[Publication],
    revision_id: int,
    publishing: bool,
) -> list[OutputState]:
    """What each output shows: a queued or running publish job wins over stored state,
    except for outputs that already hold the current revision (the job skips them)."""
    by_name = {p.target_name: p for p in publications}
    names = [*configured, *(p.target_name for p in publications if p.target_name not in configured)]
    states = []
    for name in names:
        pub = by_name.get(name)
        current = pub is not None and pub.status == "published" and pub.revision_id == revision_id
        if publishing and not current:
            states.append(OutputState(name, "publishing", "Publishing…", pub))
        elif pub is None:
            states.append(OutputState(name, "", "Not published", None))
        elif pub.status == "published":
            states.append(OutputState(name, "published", "Published", pub))
        elif pub.status == "failed":
            states.append(OutputState(name, "failed", f"Failed: {pub.last_error}", pub))
        elif pub.status == "conflict":
            states.append(OutputState(name, "conflict", "Website edited: needs decision", pub))
        else:
            states.append(OutputState(name, "", "Not finished", pub))
    return states


def _video_files(
    artifacts: Any,
    source_part_refs: Sequence[str],
    legacy_part_refs: Sequence[str],
) -> list[AudioFile]:
    """Rendered video renditions (MP4) for these parts, newest first per name."""
    chosen: dict[str, AudioFile] = {}
    for a in artifacts:
        is_video = _is_video_artifact(a)
        if not is_video or not artifact_matches_source_parts(a, source_part_refs, legacy_part_refs):
            continue
        name = str(a.meta.get("name") or a.kind)
        # Artifacts come oldest first: overwriting keeps the newest render per name.
        chosen[name] = AudioFile(a, name, None, True)
    return sorted(chosen.values(), key=lambda f: f.name)


def _reading_rows(metadata_extra: dict[str, Any]) -> list[dict[str, object]]:
    """Saved video reading spans as form rows with H:MM:SS.s timestamps."""
    rows = []
    for index, span in enumerate(metadata_extra.get("video_readings") or []):
        if not isinstance(span, dict):
            continue
        try:
            start_ms, end_ms = int(span["start_ms"]), int(span["end_ms"])
        except (KeyError, TypeError, ValueError):
            continue
        rows.append(
            {
                "index": index,
                "label": str(span.get("label") or ""),
                "start": format_hms_precise(start_ms),
                "end": format_hms_precise(end_ms),
            }
        )
    return rows


def _preview(
    artifacts: Any, source_part_refs: Sequence[str], legacy_part_refs: Sequence[str]
) -> AudioFile | None:
    """The newest whole-recording preview for these parts; it starts at recording time 0."""
    found = [
        a
        for a in artifacts
        if a.kind == "rendition"
        and a.meta.get("name") == PREVIEW_RENDITION
        and artifact_matches_source_parts(a, source_part_refs, legacy_part_refs)
    ]
    return AudioFile(found[-1], PREVIEW_RENDITION, 0, True) if found else None


def _cut_previews(
    artifacts: Any,
    boundaries: ServiceBoundaries,
    source_part_refs: Sequence[str],
    legacy_part_refs: Sequence[str],
) -> list[AudioFile]:
    """The low-quality copy of each cut: at the current boundaries if any, else the newest."""
    key = _bounds_key(boundaries)
    chosen: dict[str, AudioFile] = {}
    for a in artifacts:
        name = a.meta.get("name")
        cut = a.meta.get("boundaries")
        if (
            a.kind != "rendition"
            or name not in CUT_PREVIEW_LABELS
            or not isinstance(cut, list)
            or not artifact_matches_source_parts(a, source_part_refs, legacy_part_refs)
        ):
            continue
        start, end = (cut[1], cut[2]) if name == "sermon_preview" else (cut[0], cut[3])
        times = f"{format_tenths(start)}\N{EN DASH}{format_tenths(end)}"
        label = f"{CUT_PREVIEW_LABELS[name]} (as cut, {times})"
        previous = chosen.get(name)
        if previous is None or cut == key or not previous.current:
            chosen[name] = AudioFile(a, name, start, cut == key, label)
    return sorted(chosen.values(), key=lambda f: f.name != "sermon_preview")


__all__ = ["create_app"]
