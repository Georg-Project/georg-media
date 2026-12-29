# SPDX-License-Identifier: AGPL-3.0-only
"""Admin area (users, read-only settings, connection checks, health) and /account.

Routes are registered on the app by `register`; every admin page needs the admin role,
and every change is written to the audit log.
"""

import contextlib
import os
import re
import shutil
import smtplib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from importlib import import_module
from pathlib import Path
from typing import Annotated, Any, Final

import httpx
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from starlette.responses import Response

from georg import __version__
from georg.core.checks import CheckResult, ConnectionCheck
from georg.core.config import GeorgConfig
from georg.core.errors import ConfigError
from georg.core.settings import apply_overrides, assemble_config, value_at
from georg.db.internal_settings import is_internal_setting_key
from georg.db.marq_store import MARQ_SETTINGS_KEY
from georg.db.models import USER_ROLES
from georg.db.module_store import active_module_snapshots, make_secret_resolver, save_module_version
from georg.db.repositories import (
    AuditRepository,
    ModuleConfigRepository,
    SettingsRepository,
    UserRepository,
)
from georg.db.types import utcnow
from georg.jobs.queue import JobQueue
from georg.notify import check_smtp, redact, send_test_email
from georg.pipeline.registry import INPUT_TYPES, OUTPUT_TYPES, build_input, build_output
from georg.web.auth import (
    MIN_PASSWORD_LENGTH,
    CurrentUser,
    Forbidden,
    generate_password,
    hash_password,
    verify_password,
)
from georg.web.import_legacy import register_import_routes
from georg.web.modules_admin import register_module_routes
from georg.web.settings_view import (
    editable_settings,
    fmt,
    processor_options_model,
    secret_values,
    settings_sections,
)

CHECK_TIMEOUT_S: Final = 15.0
FAILED_WINDOW: Final = timedelta(days=7)
AUDIT_LIMIT: Final = 50
NO_TEST: Final = "No test available."
COMMIT_ENV: Final = "GEORG_GIT_COMMIT"
CHECKOUT: Final = Path(__file__).resolve().parents[3]
USERNAME: Final = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")
EMAIL: Final = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True)
class AdminDeps:
    config: GeorgConfig
    file_config: GeorgConfig
    sessions: sessionmaker[Session]
    readers: sessionmaker[Session]
    queue: JobQueue
    render: Callable[..., HTMLResponse]
    redirect: Callable[[str], Response]
    flash: Callable[..., None]
    reload_config: Callable[[], None]
    marq_transport: httpx.BaseTransport | None = None


class FormProblem(Exception):
    """A submitted admin form is invalid; the message is shown to the admin."""


def _email(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    if not EMAIL.match(value):
        raise FormProblem(f"{value!r} doesn't look like an email address.")
    return value


def _new_password(typed: str) -> tuple[str, bool]:
    """The typed password, or a generated one (True) when the field was left empty."""
    if not typed:
        return generate_password(), True
    if len(typed) < MIN_PASSWORD_LENGTH:
        raise FormProblem(f"Passwords need at least {MIN_PASSWORD_LENGTH} characters.")
    return typed, False


def _guard(
    users: UserRepository, actor: CurrentUser, target_id: int, *, removes_admin: bool
) -> None:
    """Refuse to lock everyone out: no self-disable/demote, and keep one active admin."""
    if not removes_admin:
        return
    target = users.get(target_id)
    if target.id == actor.id:
        raise FormProblem("You can't disable or demote yourself.")
    if target.role == "admin" and target.disabled_at is None and users.active_admin_count() <= 1:
        raise FormProblem(f"{target.username} is the last active admin.")


def disk(label: str, path: Path) -> dict[str, Any]:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return {"label": label, "path": str(path), "error": "not available"}
    return {
        "label": label,
        "path": str(path),
        "free": usage.free,
        "total": usage.total,
        "free_pct": 100 * usage.free / usage.total if usage.total else 0.0,
    }


def git_commit(root: Path = CHECKOUT) -> str | None:
    """`$GEORG_GIT_COMMIT`, else the checkout's HEAD when running from a git checkout."""
    if os.environ.get(COMMIT_ENV):
        return os.environ[COMMIT_ENV][:12]
    git = root / ".git"
    try:
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head[:12]
        ref = head.removeprefix("ref: ")
        if (git / ref).is_file():
            return (git / ref).read_text().strip()[:12]
        for line in (git / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split()[0][:12]
    except OSError:
        return None
    return None


def human_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.1f} TB"


def has_check(kind: str, type_name: str) -> bool:
    """Whether the registered module class for `type_name` defines `check()`."""
    target = (INPUT_TYPES if kind == "input" else OUTPUT_TYPES).get(type_name)
    if target is None:
        return False
    module_name, _, attr = target.partition(":")
    try:
        cls = getattr(import_module(module_name), attr)
    except (ImportError, AttributeError):
        return False
    return callable(getattr(cls, "check", None))


def module_check(build: Callable[[], object]) -> CheckResult:
    try:
        module = build()
    except Exception as exc:
        return CheckResult(False, f"Couldn't set up the module: {exc}")
    if not isinstance(module, ConnectionCheck):
        return CheckResult(False, NO_TEST)
    return module.check()


def rendition_rate_companion(key: str, value: Any) -> tuple[str, None] | None:
    """The other bitrate field that must become null for a valid rendition rate."""
    parts = key.split(".")
    if (
        len(parts) == 3
        and parts[0] == "renditions"
        and parts[2] in ("bitrate_kbps", "vbr_quality")
        and value is not None
    ):
        other = "vbr_quality" if parts[2] == "bitrate_kbps" else "bitrate_kbps"
        return ".".join([parts[0], parts[1], other]), None
    return None


def validate_module_setting(config: GeorgConfig, key: str) -> None:
    """Validate the module options table touched by `key` with that module's model."""
    parts = key.split(".")
    try:
        if parts[0] == "inputs":
            name, option = parts[1], parts[3]
            found = next(i for i in config.inputs if i.name == name)
            if found.type == "google_drive" and option == "stable_minutes":
                from georg.modules.inputs.google_drive import GoogleDriveInputOptions

                GoogleDriveInputOptions.model_validate(found.options)
        elif parts[0] == "processors" and len(parts) > 2 and parts[2] == "options":
            role = parts[1]
            module = getattr(config.processors, role)
            if module is not None:
                model = processor_options_model(role, module.type)
                if model is not None:
                    options = model.model_validate(module.options)
                    if (
                        module.type == "faster_whisper"
                        and parts[-1] == "model"
                        and (
                            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", options.model)
                            or Path(options.model).expanduser().exists()
                        )
                    ):
                        raise ConfigError(
                            "faster-whisper model must be a model name in Settings; "
                            "local model paths are server-only"
                        )
        elif parts[0] == "outputs":
            name = parts[1]
            found = next(o for o in config.outputs if o.name == name)
            if found.type == "wordpress":
                from georg.modules.outputs.wordpress import WordPressOptions

                options = WordPressOptions.model_validate(found.options)
                if found.renditions and set(found.renditions) != {options.rendition}:
                    raise ConfigError(
                        f"output {found.name!r} uploads rendition {options.rendition!r} "
                        f"but lists {list(found.renditions)}"
                    )
    except (StopIteration, AttributeError, IndexError) as exc:
        raise ConfigError(f"unknown editable setting {key!r}") from exc


def setting_value(row: Any, raw: str) -> Any:
    """Parse one submitted setting according to its form kind; validation comes later."""
    raw = raw.strip()
    if row.kind == "bool":
        if raw not in ("true", "false"):
            raise FormProblem("Choose yes or no.")
        return raw == "true"
    if row.kind in ("strings", "emails") and not raw:
        return []
    if not raw and row.nullable:
        return None
    if not raw:
        raise FormProblem(f"{row.label} must not be empty.")
    try:
        if row.kind == "int":
            return int(raw)
        if row.kind == "float":
            return float(raw)
        if row.kind == "date":
            return date.fromisoformat(raw).isoformat()
        if row.kind in ("strings", "emails"):
            values = [v.strip() for v in re.split(r"[\n,]", raw) if v.strip()]
            if row.kind == "emails":
                for value in values:
                    if not EMAIL.match(value):
                        raise FormProblem(f"{value!r} doesn't look like an email address.")
            return values
    except ValueError as exc:
        raise FormProblem(f"{row.label}: {exc}") from None
    if row.choices and raw not in row.choices:
        raise FormProblem(f"{row.label} must be one of {', '.join(row.choices)}.")
    return raw


def health_data(config: GeorgConfig, queue: JobQueue) -> dict[str, Any]:
    """Version, disk space and job counts, shown to admins on the Dashboard."""
    return {
        "disks": [disk("Data directory", config.data_dir), disk("Root filesystem", Path("/"))],
        "counts": queue.counts(),
        "failed": queue.failed_since(utcnow() - FAILED_WINDOW),
        "version": __version__,
        "commit": git_commit(),
        "last_finished": queue.last_finished_at(),
    }


def register(app: FastAPI, deps: AdminDeps, current_user: Callable[..., CurrentUser]) -> None:
    config, sessions, readers = deps.config, deps.sessions, deps.readers
    file_config = deps.file_config
    render, redirect, flash = deps.render, deps.redirect, deps.flash
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="georg-check")

    def admin_user(user: Annotated[CurrentUser, Depends(current_user)]) -> CurrentUser:
        if not user.is_admin:
            raise Forbidden("Only admins can open the admin area.")
        return user

    Admin = Annotated[CurrentUser, Depends(admin_user)]
    User = Annotated[CurrentUser, Depends(current_user)]

    def audit(
        session: Session, actor: CurrentUser, action: str, target: str | None, **detail: Any
    ) -> None:
        AuditRepository(session).add(actor.id, action, target, detail)

    def run_check(fn: Callable[[], CheckResult]) -> CheckResult:
        def guarded() -> CheckResult:
            try:
                return fn()
            except Exception as exc:
                return CheckResult(False, f"Check failed: {exc}")

        future = executor.submit(guarded)
        try:
            result = future.result(timeout=CHECK_TIMEOUT_S)
        except TimeoutError:
            result = CheckResult(False, f"No answer within {CHECK_TIMEOUT_S:.0f} s.")
        return CheckResult(
            result.ok,
            redact(result.message, secret_values(config, resolver=make_secret_resolver(readers))),
        )

    # --- users ------------------------------------------------------------------------

    def wordpress_mode() -> bool:
        return config.wordpress_auth is not None and config.wordpress_auth.enabled

    def wordpress_user_flags(users: list[Any]) -> dict[int, bool]:
        """user id -> potential-admin flag, from the bridge's signed users list."""
        auth = config.wordpress_auth
        if auth is None or not auth.enabled:
            return {}
        rows: dict[int, bool] = {}
        try:
            from urllib.parse import urlsplit

            import httpx

            from georg.modules.outputs.wordpress_signing import GeorgSigner, decode_secret

            secret = decode_secret(make_secret_resolver(readers)(auth.key))
            base = auth.site_url.rstrip("/")
            rest_path = urlsplit(base).path.rstrip("/") + "/wp-json"
            signer = GeorgSigner(auth.key_id, secret, rest_path=rest_path)
            with httpx.Client(timeout=5.0, auth=signer) as client:
                response = client.get(base + "/wp-json/georg/v1/users")
            response.raise_for_status()
            by_wp = {
                str(row["id"]): bool(row.get("potential_admin"))
                for row in response.json().get("users", [])
            }
            rows = {
                user.id: by_wp[user.external_id]
                for user in users
                if user.external_id is not None and user.external_id in by_wp
            }
        except Exception:
            return {}
        return rows

    def users_page(
        request: Request,
        user: CurrentUser,
        *,
        shown: dict[str, str] | None = None,
        error: str | None = None,
    ) -> HTMLResponse:
        with readers() as session:
            users = list(UserRepository(session).all())
        flags = wordpress_user_flags(users) if wordpress_mode() else {}
        rows = [
            type(
                "UserRow",
                (),
                {
                    **{
                        k: getattr(u, k)
                        for k in (
                            "id",
                            "username",
                            "role",
                            "email",
                            "created_at",
                            "last_login_at",
                            "disabled_at",
                        )
                    },
                    "potential_admin": flags.get(u.id, False),
                },
            )()
            for u in users
        ]
        context = {
            "users": rows,
            "roles": USER_ROLES,
            "shown": shown,
            "error": error,
            "wordpress_mode": wordpress_mode(),
        }
        response = render(
            request, "admin_users.html", context, user=user, status_code=400 if error else 200
        )
        if shown:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/admin/users", response_class=HTMLResponse)
    def admin_users(request: Request, user: Admin) -> HTMLResponse:
        return users_page(request, user)

    def local_only() -> Response | None:
        if wordpress_mode():
            return PlainTextResponse(
                "WordPress sign-in is enabled; users and roles are managed on the website.",
                status_code=403,
            )
        return None

    @app.post("/admin/users", response_class=HTMLResponse)
    def add_user(
        request: Request,
        user: Admin,
        username: Annotated[str, Form()],
        role: Annotated[str, Form()],
        email: Annotated[str, Form()] = "",
        password: Annotated[str, Form()] = "",
    ) -> Response:
        if (blocked := local_only()) is not None:
            return blocked
        username = username.strip()
        try:
            if not USERNAME.match(username):
                raise FormProblem("Usernames are 1 to 64 letters, digits, '.', '_', '@' or '-'.")
            if role not in USER_ROLES:
                raise FormProblem(f"Unknown role {role!r}.")
            address = _email(email)
            secret, generated = _new_password(password)
            with sessions.begin() as session:
                UserRepository(session).add(username, hash_password(secret), role, email=address)
                audit(session, user, "user.add", username, role=role, generated=generated)
        except FormProblem as exc:
            return users_page(request, user, error=str(exc))
        except IntegrityError:
            return users_page(request, user, error=f"User {username!r} already exists.")
        if generated:
            return users_page(request, user, shown={"username": username, "password": secret})
        flash(request, f"Added {role} {username}.")
        return redirect("/admin/users")

    def change_user(
        request: Request,
        user: CurrentUser,
        user_id: int,
        change: Callable[[Session, UserRepository], str],
    ) -> Response:
        if (blocked := local_only()) is not None:
            return blocked
        try:
            with sessions.begin() as session:
                message = change(session, UserRepository(session))
        except FormProblem as exc:
            return users_page(request, user, error=str(exc))
        flash(request, message)
        return redirect("/admin/users")

    @app.post("/admin/users/{user_id}/role", response_class=HTMLResponse)
    def set_role(
        request: Request, user_id: int, user: Admin, role: Annotated[str, Form()]
    ) -> Response:
        def change(session: Session, users: UserRepository) -> str:
            if role not in USER_ROLES:
                raise FormProblem(f"Unknown role {role!r}.")
            target = users.get(user_id)
            if target.role == role:
                return f"{target.username} is already {role}."
            _guard(users, user, user_id, removes_admin=target.role == "admin")
            old = target.role
            users.set_role(user_id, role)
            audit(session, user, "user.role", target.username, old=old, new=role)
            return f"{target.username} is now {role}."

        return change_user(request, user, user_id, change)

    @app.post("/admin/users/{user_id}/disable", response_class=HTMLResponse)
    def disable_user(request: Request, user_id: int, user: Admin) -> Response:
        def change(session: Session, users: UserRepository) -> str:
            _guard(users, user, user_id, removes_admin=True)
            target = users.set_disabled(user_id, utcnow())
            audit(session, user, "user.disable", target.username)
            return f"Disabled {target.username}; they are logged out on their next request."

        return change_user(request, user, user_id, change)

    @app.post("/admin/users/{user_id}/enable", response_class=HTMLResponse)
    def enable_user(request: Request, user_id: int, user: Admin) -> Response:
        def change(session: Session, users: UserRepository) -> str:
            target = users.set_disabled(user_id, None)
            audit(session, user, "user.enable", target.username)
            return f"Enabled {target.username}."

        return change_user(request, user, user_id, change)

    @app.post("/admin/users/{user_id}/email", response_class=HTMLResponse)
    def set_user_email(
        request: Request, user_id: int, user: Admin, email: Annotated[str, Form()] = ""
    ) -> Response:
        def change(session: Session, users: UserRepository) -> str:
            target = users.set_email(user_id, _email(email))
            audit(session, user, "user.email", target.username, set=target.email is not None)
            return f"Saved the email address of {target.username}."

        return change_user(request, user, user_id, change)

    @app.post("/admin/users/{user_id}/password", response_class=HTMLResponse)
    def reset_password(
        request: Request, user_id: int, user: Admin, password: Annotated[str, Form()] = ""
    ) -> Response:
        if (blocked := local_only()) is not None:
            return blocked
        try:
            secret, generated = _new_password(password)
            with sessions.begin() as session:
                target = UserRepository(session).set_password(user_id, hash_password(secret))
                name = target.username
                audit(session, user, "user.password_reset", name, generated=generated)
        except FormProblem as exc:
            return users_page(request, user, error=str(exc))
        if generated:
            return users_page(request, user, shown={"username": name, "password": secret})
        flash(request, f"Changed the password of {name}.")
        return redirect("/admin/users")

    # --- own account ------------------------------------------------------------------

    def account_hidden() -> Response | None:
        if wordpress_mode():
            return PlainTextResponse("Not Found", status_code=404)
        return None

    def account_page(request: Request, user: CurrentUser, error: str | None = None) -> Response:
        with readers() as session:
            email = UserRepository(session).get(user.id).email
        context = {"email": email, "error": error}
        return render(
            request, "account.html", context, user=user, status_code=400 if error else 200
        )

    @app.get("/account", response_class=HTMLResponse)
    def account(request: Request, user: User) -> Response:
        return account_hidden() or account_page(request, user)

    @app.post("/account/password", response_class=HTMLResponse)
    def change_own_password(
        request: Request,
        user: User,
        current: Annotated[str, Form()],
        new: Annotated[str, Form()],
        confirm: Annotated[str, Form()],
    ) -> Response:
        if hidden := account_hidden():
            return hidden
        try:
            if new != confirm:
                raise FormProblem("The new passwords don't match.")
            if len(new) < MIN_PASSWORD_LENGTH:
                raise FormProblem(f"Passwords need at least {MIN_PASSWORD_LENGTH} characters.")
            with sessions.begin() as session:
                users = UserRepository(session)
                if not verify_password(users.get(user.id).password_hash, current):
                    raise FormProblem("The current password is wrong.")
                users.set_password(user.id, hash_password(new))
                audit(session, user, "account.password", user.username)
        except FormProblem as exc:
            return account_page(request, user, str(exc))
        flash(request, "Your password was changed.")
        return redirect("/account")

    @app.post("/account/email", response_class=HTMLResponse)
    def change_own_email(
        request: Request, user: User, email: Annotated[str, Form()] = ""
    ) -> Response:
        if hidden := account_hidden():
            return hidden
        try:
            address = _email(email)
            with sessions.begin() as session:
                UserRepository(session).set_email(user.id, address)
                audit(session, user, "account.email", user.username, set=address is not None)
        except FormProblem as exc:
            return account_page(request, user, str(exc))
        flash(request, "Your email address was saved.")
        return redirect("/account")

    # --- settings and connection checks -----------------------------------------------

    def load_overrides() -> dict[str, Any]:
        with readers() as session:
            return {
                key: value
                for key, value in SettingsRepository(session).values().items()
                if key != MARQ_SETTINGS_KEY and not is_internal_setting_key(key)
            }

    def apply_database_settings() -> dict[str, Any]:
        """Refresh the shared runtime config from file + DB; returns the override rows."""
        deps.reload_config()
        return load_overrides()

    def settings_page(
        request: Request, user: CurrentUser, *, error: str | None = None
    ) -> HTMLResponse:
        overrides = load_overrides()
        with readers() as session:
            email = UserRepository(session).get(user.id).email
        editable = editable_settings(file_config, config, overrides)
        context = {
            "sections": settings_sections(config, has_check),
            "editable": editable,
            "my_email": email,
            "error": error,
            "fmt": fmt,
        }
        return render(
            request,
            "admin_settings.html",
            context,
            user=user,
            status_code=400 if error else 200,
        )

    apply_database_settings()

    @app.get("/admin/settings", response_class=HTMLResponse)
    def admin_settings(request: Request, user: User) -> HTMLResponse:
        return settings_page(request, user)

    def editable_row(key: str) -> Any:
        overrides = load_overrides()
        row = next(
            (r for r in editable_settings(file_config, config, overrides) if r.key == key), None
        )
        if row is None:
            raise FormProblem("That setting is not editable in Georg.")
        return row

    def validated_candidate(key: str, value: Any, overrides: dict[str, Any]) -> GeorgConfig:
        proposed = dict(overrides)
        proposed[key] = value
        if (companion := rendition_rate_companion(key, value)) is not None:
            proposed[companion[0]] = companion[1]
        with readers() as session:
            modules = active_module_snapshots(session)
        try:
            candidate = assemble_config(file_config, proposed, modules)
            validate_module_setting(candidate, key)
        except Exception as exc:
            message = str(exc)
            if hasattr(exc, "errors"):
                try:
                    first = exc.errors()[0]
                    message = f"{first.get('msg', message)}"
                except Exception:
                    pass
            raise FormProblem(f"Invalid value for {key}: {message}") from None
        return candidate

    @app.post("/admin/settings", response_class=HTMLResponse)
    def change_setting(
        request: Request,
        user: Admin,
        key: Annotated[str, Form()],
        value: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            row = editable_row(key)
            parsed = setting_value(row, value)
            if row.module_backed:
                parts = key.split(".")
                if len(parts) != 4 or parts[0] != "outputs" or parts[2] != "options":
                    raise FormProblem("Unsupported module-backed setting.")
                out_name, field = parts[1], parts[3]
                from georg.modules.outputs.wordpress import WordPressOptions

                old = row.value
                with sessions.begin() as session:
                    repo = ModuleConfigRepository(session)
                    mod = repo.by_name("output", out_name)
                    if mod is None:
                        raise FormProblem(f"Output {out_name!r} was not found.")
                    prev = repo.current_version(mod.id)
                    updated = dict(prev.options)
                    updated[field] = parsed
                    to_check = dict(updated)
                    if to_check.get("key") == "dbsecret:":
                        to_check["key"] = "placeholder"
                    try:
                        WordPressOptions.model_validate(to_check)
                    except Exception as exc:
                        message = str(exc)
                        if hasattr(exc, "errors"):
                            with contextlib.suppress(Exception):
                                message = str(exc.errors()[0].get("msg", message))
                        raise FormProblem(f"Invalid value for {key}: {message}") from None
                    ver = save_module_version(session, mod.id, options=updated, created_by=user.id)
                    audit(
                        session,
                        user,
                        "settings.change",
                        key,
                        old=old,
                        new=parsed,
                        version=ver.number,
                    )
                apply_database_settings()
                flash(request, f"Saved {row.label}.")
                return redirect("/admin/settings")

            overrides = load_overrides()
            validated_candidate(key, parsed, overrides)
            old = row.value
            companion = rendition_rate_companion(key, parsed)
            with sessions.begin() as session:
                settings = SettingsRepository(session)
                settings.set(key, parsed, user.id)
                detail: dict[str, Any] = {"old": old, "new": parsed}
                if companion is not None:
                    companion_key, companion_value = companion
                    settings.set(companion_key, companion_value, user.id)
                    detail["companion"] = {
                        companion_key: {
                            "old": value_at(config, companion_key),
                            "new": companion_value,
                        }
                    }
                audit(session, user, "settings.change", key, **detail)
        except FormProblem as exc:
            return settings_page(request, user, error=str(exc))
        apply_database_settings()
        flash(request, f"Saved {row.label}.")
        return redirect("/admin/settings")

    @app.post("/admin/settings/revert", response_class=HTMLResponse)
    def revert_setting(request: Request, user: Admin, key: Annotated[str, Form()]) -> Response:
        try:
            row = editable_row(key)
            if row.module_backed:
                raise FormProblem("Restore previous output settings from Inputs & Outputs.")
            overrides = load_overrides()
            if key not in overrides:
                raise FormProblem(f"{row.label} already uses the file value.")
            removed = {key}
            parts = key.split(".")
            companion_key = None
            if (
                len(parts) == 3
                and parts[0] == "renditions"
                and parts[2]
                in (
                    "bitrate_kbps",
                    "vbr_quality",
                )
            ):
                other = "vbr_quality" if parts[2] == "bitrate_kbps" else "bitrate_kbps"
                companion_key = ".".join([parts[0], parts[1], other])
                removed.add(companion_key)
            proposed = {k: v for k, v in overrides.items() if k not in removed}
            try:
                apply_overrides(file_config, proposed)
            except Exception as exc:
                raise FormProblem(f"Cannot revert {key}: {exc}") from None
            old = row.value
            detail: dict[str, Any] = {"old": old, "new": row.file_value}
            if companion_key is not None and companion_key in overrides:
                detail["companion"] = {
                    companion_key: {
                        "old": value_at(config, companion_key),
                        "new": value_at(file_config, companion_key),
                    }
                }
            with sessions.begin() as session:
                settings = SettingsRepository(session)
                for removed_key in removed:
                    settings.delete(removed_key)
                audit(session, user, "settings.revert", key, **detail)
        except FormProblem as exc:
            return settings_page(request, user, error=str(exc))
        apply_database_settings()
        flash(request, f"Reverted {row.label} to the file value.")
        return redirect("/admin/settings")

    def check_response(
        request: Request, user: CurrentUser, target: str, result: CheckResult
    ) -> HTMLResponse:
        with sessions.begin() as session:
            audit(session, user, "check.run", target, ok=result.ok)
        return render(request, "_check_result.html", {"result": result}, user=user)

    @app.post("/admin/checks/{kind}/{name}", response_class=HTMLResponse)
    def run_module_check(request: Request, kind: str, name: str, user: Admin) -> Response:
        build: Callable[[], object]
        resolver = make_secret_resolver(readers)
        if kind == "input":
            found_input = next((i for i in config.inputs if i.name == name), None)
            if found_input is None:
                return PlainTextResponse(f"no input named {name!r}", status_code=404)
            build = lambda: build_input(found_input, resolver=resolver)  # noqa: E731
        elif kind == "output":
            found_output = next((o for o in config.outputs if o.name == name), None)
            if found_output is None:
                return PlainTextResponse(f"no output named {name!r}", status_code=404)
            build = lambda: build_output(  # noqa: E731
                found_output, timezone=config.timezone, resolver=resolver, data_dir=config.data_dir
            )
        elif kind == "email" and name == "smtp":
            smtp = config.review.smtp
            if smtp is None:
                return check_response(request, user, "email", CheckResult(False, NO_TEST))
            result = run_check(lambda: check_smtp(smtp, smtplib.SMTP))
            return check_response(request, user, "email:smtp", result)
        elif kind == "email" and name == "me":
            return send_me(request, user)
        else:
            return PlainTextResponse(f"unknown check {kind!r}", status_code=404)
        return check_response(
            request, user, f"{kind}:{name}", run_check(lambda: module_check(build))
        )

    def send_me(request: Request, user: CurrentUser) -> HTMLResponse:
        smtp = config.review.smtp
        with readers() as session:
            email = UserRepository(session).get(user.id).email
        if smtp is None:
            result = CheckResult(False, "Email (SMTP) is not configured.")
        elif email is None:
            result = CheckResult(False, "Add your email address on the Account page first.")
        else:
            result = run_check(
                lambda: send_test_email(smtp, email, instance=config.instance, factory=smtplib.SMTP)
            )
        return check_response(request, user, "email:test", result)

    register_module_routes(
        app,
        config=config,
        sessions=sessions,
        readers=readers,
        admin_user=admin_user,
        render=render,
        redirect=redirect,
        flash=flash,
        apply_database_settings=apply_database_settings,
        run_check=run_check,
        has_check=has_check,
        queue=deps.queue,
    )

    register_import_routes(
        app,
        config=config,
        sessions=sessions,
        readers=readers,
        admin_user=admin_user,
        render=render,
        redirect=redirect,
        flash=flash,
        queue=deps.queue,
    )

    from georg.web.oidc_auth_admin import make_oidc_context, register_oidc_signin_routes
    from georg.web.wordpress_auth_admin import register_signin_routes

    signin_page = register_signin_routes(
        app,
        config=config,
        sessions=sessions,
        readers=readers,
        admin_user=admin_user,
        render=render,
        redirect=redirect,
        flash=flash,
        apply_database_settings=apply_database_settings,
        extra_context=make_oidc_context(config, readers),
    )

    register_oidc_signin_routes(
        app,
        config=config,
        sessions=sessions,
        readers=readers,
        admin_user=admin_user,
        render=render,
        redirect=redirect,
        flash=flash,
        apply_database_settings=apply_database_settings,
        signin_page=signin_page,
    )

    from georg.web.marq_admin import register_marq_routes

    register_marq_routes(
        app,
        sessions=sessions,
        readers=readers,
        admin_user=admin_user,
        render=render,
        redirect=redirect,
        flash=flash,
        marq_transport=deps.marq_transport,
    )
