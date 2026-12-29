# SPDX-License-Identifier: AGPL-3.0-only
"""Admin routes for managing versioned input/output configurations and history."""

import asyncio
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from sqlalchemy.orm import Session, sessionmaker

from georg.core.checks import CheckResult, ConnectionCheck
from georg.core.config import GeorgConfig, OutputConfig
from georg.core.errors import ConfigError
from georg.core.secrets import load_secret_box
from georg.db.module_store import (
    create_module_with_secrets,
    make_secret_resolver,
    restore_module_version,
    save_module_version,
)
from georg.db.repositories import AuditRepository, ModuleConfigRepository
from georg.jobs.queue import JobQueue
from georg.notify import redact
from georg.pipeline.registry import build_input, build_output
from georg.pipeline.service import REBUILD_OUTPUT, video_rendition_names
from georg.web.auth import CurrentUser
from georg.web.module_forms import (
    ASSET_FIELDS,
    INPUT_TYPE_LABELS,
    MODULE_NAME_RE,
    OUTPUT_TYPE_LABELS,
    UI_CREATABLE_INPUT_TYPES,
    UI_CREATABLE_OUTPUT_TYPES,
    apply_asset_uploads,
    build_candidate_for_test,
    fields_for,
    format_field_value,
    parse_form_options,
    secret_status,
)
from georg.web.settings_view import fmt, mask

SOURCE_LABELS = {
    "toml_import": "Imported from file",
    "ui": "Edited",
    "restore": "Restored",
}


# Options whose change rethemes or re-labels the public archive without touching any
# sermon audio: saving one of them on an enabled `static_archive` output enqueues a
# lightweight rebuild job (ADR 0006 §7).
def _branding_bool_fields() -> frozenset[str]:
    """Boolean branding fields: absent in options saved before they existed, so a
    missing stored value means the same as `False` when comparing for changes."""
    from georg.modules.outputs.static_archive.options import StaticArchiveOptions

    return frozenset(
        name
        for name, field in StaticArchiveOptions.model_fields.items()
        if field.annotation is bool and name in BRANDING_FIELDS
    )


BRANDING_FIELDS: frozenset[str] = frozenset(
    {
        "base_url",
        "accent",
        "background",
        "surface",
        "text",
        "muted_text",
        "font_preset",
        "church_name",
        "archive_title",
        "church_url",
        "logo_asset",
        "favicon_asset",
        "apple_touch_icon_asset",
        "body_woff2_asset",
        "heading_woff2_asset",
        "body_font_family",
        "heading_font_family",
        "body_font_size_px",
        "feed_title",
        "feed_description",
        "feed_language",
        "feed_author",
        "feed_artwork_url",
        "feed_category",
        "feed_subcategory",
        "feed_keywords",
        "feed_explicit",
        "feed_owner_name",
        "feed_owner_email",
        "feed_migration_mode",
        "year_grouping",
        "phone_sermon_rendition",
        "phone_service_rendition",
        "phone_stream_pcm",
        "phone_limit",
        "phone_greeting_url",
        "include_bulletin_pdf",
        "include_sermon_video",
        "analytics_provider",
        "analytics_endpoint_url",
        "analytics_site_id",
        "podcast_op3_prefix",
    }
)


async def _extract_asset_files(module_type: str, form: Any) -> dict[str, bytes]:
    """Read uploaded branding asset bytes out of a multipart form (empty when the
    file input was left blank). Never trusts the browser-supplied filename. Reads at
    most one byte past the kind's size limit, so an oversized upload is rejected
    without ever being fully loaded into memory."""
    from georg.core.assets import MAX_FAVICON_BYTES, MAX_LOGO_BYTES, MAX_VIDEO_ASSET_BYTES

    limits = {
        "logo": MAX_LOGO_BYTES,
        "favicon": MAX_FAVICON_BYTES,
        "intro": MAX_VIDEO_ASSET_BYTES,
        "outro": MAX_VIDEO_ASSET_BYTES,
    }
    files: dict[str, bytes] = {}
    for spec in ASSET_FIELDS.get(module_type, ()):
        upload = form.get(f"asset_{spec.name}")
        if upload is None or not getattr(upload, "filename", ""):
            continue
        data = await upload.read(limits.get(spec.name, MAX_LOGO_BYTES) + 1)
        files[spec.name] = data
    return files


def _enqueue_rebuild(queue: JobQueue, name: str) -> int | None:
    """Enqueue a lightweight archive rebuild unless one is already queued for `name`.

    Only a queued job deduplicates: a running rebuild reads its configuration when it
    starts, so a branding save made while it runs needs a fresh job to take effect.
    """
    for job in queue.list(status="queued"):
        if job.kind == REBUILD_OUTPUT and job.payload.get("output") == name:
            return None
    return queue.enqueue(REBUILD_OUTPUT, {"output": name})


def register_module_routes(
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
    run_check: Callable[[Callable[[], CheckResult]], CheckResult],
    has_check: Callable[[str, str], bool],
    queue: JobQueue,
) -> None:
    """Register `/admin/inputs-outputs` routes on `app`."""
    Admin = Annotated[CurrentUser, Depends(admin_user)]

    def audit(
        session: Session, actor: CurrentUser, action: str, target: str | None, **detail: Any
    ) -> None:
        AuditRepository(session).add(actor.id, action, target, detail)

    def _type_label(kind: str, module_type: str) -> str:
        table = INPUT_TYPE_LABELS if kind == "input" else OUTPUT_TYPE_LABELS
        return table.get(module_type, module_type)

    def _secrets_key_configured() -> bool:
        try:
            return load_secret_box() is not None
        except ConfigError:
            return False

    def _effective_output_renditions(
        module_type: str,
        renditions: tuple[str, ...],
        options: dict[str, Any],
        previous_options: dict[str, Any] | None = None,
    ) -> tuple[str, ...]:
        """Configured archive phone renditions are required output artifacts too."""
        if module_type != "static_archive":
            return renditions
        phone_fields = ("phone_sermon_rendition", "phone_service_rendition")

        def configured_phone_renditions(source: dict[str, Any]) -> set[str]:
            configured: set[str] = set()
            for field in phone_fields:
                rendition = source.get(field)
                if isinstance(rendition, str) and rendition:
                    configured.add(rendition)
            return configured

        current_phone = configured_phone_renditions(options)
        previous_phone = (
            configured_phone_renditions(previous_options) if previous_options is not None else set()
        )
        removable = previous_phone - current_phone
        effective = [r for r in dict.fromkeys(renditions) if r not in removable]
        for rendition in sorted(current_phone):
            if rendition not in effective:
                effective.append(rendition)
        return tuple(effective)

    def _validate_output_invariants(
        name: str,
        module_type: str,
        options: dict[str, Any],
        renditions: tuple[str, ...],
        transcript: bool,
    ) -> str | None:
        audio_renditions = {r.name for r in config.renditions}
        for r in renditions:
            if not r or r not in audio_renditions:
                return f"Unknown rendition {r!r}."
        # Video rendition names are output-specific, so media-agnostic file drops
        # select them by option rather than through the static MP3 rendition list.
        option_renditions = set(audio_renditions)
        if module_type in {"sftp", "google_drive_upload"}:
            option_renditions |= video_rendition_names(config.outputs)
        if "rendition" in options:
            opt_r = options.get("rendition")
            if not isinstance(opt_r, str) or not opt_r or opt_r not in option_renditions:
                return f"Unknown rendition {opt_r!r}."
        for phone_field in ("phone_sermon_rendition", "phone_service_rendition"):
            phone_rendition = options.get(phone_field)
            if phone_rendition is not None and (
                not isinstance(phone_rendition, str) or phone_rendition not in audio_renditions
            ):
                return f"Unknown rendition {phone_rendition!r}."
        # Valid 32-byte base64url placeholder so key-length validators pass for stored/env refs.
        dummy = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
        safe_opts = {
            k: (dummy if isinstance(v, str) and v.startswith(("env:", "dbsecret:")) else v)
            for k, v in options.items()
        }
        if (
            module_type == "sftp"
            and isinstance(options.get("private_key"), str)
            and options["private_key"].startswith(("env:", "dbsecret:"))
        ):
            safe_opts["private_key"] = None
            if not safe_opts.get("password") and not safe_opts.get("key_path"):
                safe_opts["password"] = dummy
        candidate = OutputConfig(
            name=name,
            type=module_type,
            options=safe_opts,
            renditions=renditions,
            transcript=transcript,
        )
        try:
            build_output(
                candidate,
                timezone=config.timezone,
                resolver=lambda _: dummy,
                data_dir=config.data_dir,
            )
        except Exception as exc:
            return str(exc)
        return None

    @app.get("/admin/inputs-outputs", response_class=HTMLResponse)
    def list_modules(request: Request, user: Admin) -> HTMLResponse:
        with readers() as session:
            repo = ModuleConfigRepository(session)
            inputs = []
            outputs = []
            removed = []
            for mod in repo.list_all(include_deleted=True):
                ver = repo.current_version(mod.id)
                all_vers = repo.versions(mod.id)
                last_worked = ver.last_worked_at or next(
                    (v.last_worked_at for v in all_vers if v.last_worked_at is not None), None
                )
                row = {
                    "id": mod.id,
                    "kind": mod.kind,
                    "name": mod.name,
                    "module_type": mod.module_type,
                    "type_label": _type_label(mod.kind, mod.module_type),
                    "enabled": mod.enabled,
                    "deleted_at": mod.deleted_at,
                    "version_id": ver.id,
                    "version_number": ver.number,
                    "version_count": len(all_vers),
                    "created_at": ver.created_at,
                    "last_worked_at": ver.last_worked_at,
                    "any_last_worked_at": last_worked,
                    "checkable": has_check(mod.kind, mod.module_type),
                }
                if mod.deleted_at is not None:
                    removed.append(row)
                elif mod.kind == "input":
                    inputs.append(row)
                else:
                    outputs.append(row)
        return render(
            request,
            "admin_inputs_outputs.html",
            {
                "inputs": inputs,
                "outputs": outputs,
                "removed": removed,
                "secrets_key_configured": _secrets_key_configured(),
                "input_types": [(t, INPUT_TYPE_LABELS[t]) for t in UI_CREATABLE_INPUT_TYPES],
                "output_types": [(t, OUTPUT_TYPE_LABELS[t]) for t in UI_CREATABLE_OUTPUT_TYPES],
            },
            user=user,
        )

    def _render_form(
        request: Request,
        user: CurrentUser,
        *,
        kind: Literal["input", "output"],
        module_type: str,
        mode: Literal["new", "edit"],
        module_id: int | None = None,
        name: str = "",
        options: dict[str, Any] | None = None,
        renditions: tuple[str, ...] = (),
        transcript: bool = False,
        has_ciphertext: bool = False,
        error: str | None = None,
        field_errors: dict[str, str] | None = None,
    ) -> HTMLResponse:
        opts = options or {}
        box_ok = _secrets_key_configured()
        specs = fields_for(module_type)
        if module_type == "static_archive":
            # Branding is rediscovered automatically from `church_url` on every
            # archive rebuild (ADR 0006 §7): the form no longer prompts for it.
            # Stored values are unaffected — they persist as the last-known
            # fallback for when the main website is unreachable.
            specs = [
                spec
                for spec in specs
                if spec.name not in ("church_name", "archive_title", "accent", "background")
            ]
        asset_fields = [
            {
                "spec": spec,
                "current": opts.get(f"{spec.name}_asset") or opts.get(f"{spec.name}_path"),
            }
            for spec in ASSET_FIELDS.get(module_type, ())
            if module_type != "static_archive" or spec.name in ("intro", "outro")
        ]
        theme_warning_list: list[str] = []
        if module_type == "static_archive":
            from georg.modules.outputs.static_archive.options import (
                StaticArchiveOptions,
                theme_warnings,
            )

            try:
                theme_warning_list = theme_warnings(
                    StaticArchiveOptions.model_validate(
                        {k: v for k, v in opts.items() if v is not None}
                    )
                )
            except Exception:
                theme_warning_list = []
        rendered_fields = [
            {
                "spec": spec,
                "value": format_field_value(spec, opts),
                "secret_status": (
                    secret_status(
                        opts.get(spec.name),
                        has_ciphertext=has_ciphertext,
                        box_configured=box_ok,
                    )
                    if spec.is_secret
                    else None
                ),
            }
            for spec in specs
        ]
        advanced_field_names: tuple[str, ...] = (
            "prefix",
            "timezone",
            "addressing_style",
            "cloudfront_distribution_id",
            "rendition",
            "phone_sermon_rendition",
            "phone_service_rendition",
            "phone_stream_pcm",
            "phone_limit",
            "phone_greeting_url",
            "include_bulletin_pdf",
            "include_sermon_video",
            "video_mode",
            "video_rendition",
            "video_bitrate_kbps",
            "video_width",
            "video_height",
            "draw_overlay_badges",
            "transition_fade_ms",
            "intro_asset",
            "outro_asset",
            "background",
            "surface",
            "text",
            "muted_text",
            "font_preset",
            "feed_title",
            "feed_description",
            "feed_language",
            "feed_author",
            "feed_artwork_url",
            "feed_category",
            "feed_subcategory",
            "feed_keywords",
            "feed_explicit",
            "feed_owner_name",
            "feed_owner_email",
            "feed_migration_mode",
            "legacy_base_url",
        )
        if module_type != "static_archive":
            advanced_field_names = ()
        template = (
            "_module_config_form.html"
            if request.headers.get("hx-request")
            else "admin_module_form.html"
        )
        return render(
            request,
            template,
            {
                "mode": mode,
                "kind": kind,
                "module_type": module_type,
                "type_label": _type_label(kind, module_type),
                "module_id": module_id,
                "name": name,
                "fields": rendered_fields,
                "available_renditions": [r.name for r in config.renditions],
                "selected_renditions": set(renditions),
                "transcript": transcript,
                "checkable": has_check(kind, module_type),
                "secrets_key_configured": box_ok,
                "asset_fields": asset_fields,
                "theme_warnings": theme_warning_list,
                "error": error,
                "field_errors": field_errors or {},
                "advanced_fields": list(advanced_field_names),
                "advanced_open": bool(
                    field_errors
                    and any(
                        name in advanced_field_names
                        or name
                        in (
                            "favicon",
                            "favicon_asset",
                            "intro",
                            "intro_asset",
                            "outro",
                            "outro_asset",
                        )
                        for name in field_errors
                    )
                ),
            },
            user=user,
            status_code=400 if error else 200,
        )

    @app.get("/admin/inputs-outputs/new", response_class=HTMLResponse)
    def new_module_form(
        request: Request,
        user: Admin,
        kind: str = "output",
        module_type: str = "",
    ) -> Response:
        if kind not in ("input", "output"):
            return PlainTextResponse("kind must be input or output", status_code=400)
        allowed = UI_CREATABLE_INPUT_TYPES if kind == "input" else UI_CREATABLE_OUTPUT_TYPES
        chosen = module_type if module_type in allowed else allowed[0]
        return _render_form(
            request,
            user,
            kind="input" if kind == "input" else "output",
            module_type=chosen,
            mode="new",
        )

    @app.post("/admin/inputs-outputs/new", response_class=HTMLResponse)
    async def create_module(request: Request, user: Admin) -> Response:
        form = await request.form()
        kind_raw = str(form.get("kind", "")).strip()
        module_type = str(form.get("module_type", "")).strip()
        name = str(form.get("name", "")).strip()
        if kind_raw not in ("input", "output"):
            return PlainTextResponse("invalid kind", status_code=400)
        kind: Literal["input", "output"] = "input" if kind_raw == "input" else "output"
        allowed = UI_CREATABLE_INPUT_TYPES if kind == "input" else UI_CREATABLE_OUTPUT_TYPES
        if module_type not in allowed:
            return PlainTextResponse("unsupported module type", status_code=400)
        renditions = tuple(str(r) for r in form.getlist("renditions"))
        transcript = bool(form.get("transcript"))

        options, new_secrets, _, err, field_errors = parse_form_options(module_type, form)
        if kind == "output":
            renditions = _effective_output_renditions(module_type, renditions, options)
        if not MODULE_NAME_RE.match(name):
            err = err or ("Name must start with a lowercase letter and use only a-z, 0-9, _ or -.")
            field_errors.setdefault(
                "name", "Use lowercase letters, numbers, _ or -; start with a letter."
            )
        if not err:
            asset_files = await _extract_asset_files(module_type, form)
            err = apply_asset_uploads(
                module_type,
                form=form,
                files=asset_files,
                options=options,
                existing_options={},
                data_dir=config.data_dir,
            )
        if not err and kind == "output":
            err = _validate_output_invariants(name, module_type, options, renditions, transcript)
        if err:
            return _render_form(
                request,
                user,
                kind=kind,
                module_type=module_type,
                mode="new",
                name=name,
                options=options,
                renditions=renditions,
                transcript=transcript,
                error=err,
                field_errors=field_errors,
            )

        try:
            with sessions.begin() as session:
                repo = ModuleConfigRepository(session)
                if repo.by_name(kind, name) is not None:
                    raise ConfigError(f"An {kind} named {name!r} already exists.")
                _, ver = create_module_with_secrets(
                    session,
                    kind=kind,
                    name=name,
                    module_type=module_type,
                    options=options,
                    secrets=new_secrets,
                    renditions=renditions if kind == "output" else (),
                    transcript=transcript if kind == "output" else False,
                    created_by=user.id,
                )
                audit(
                    session,
                    user,
                    "module.create",
                    f"{kind}:{name}",
                    module_type=module_type,
                    version=ver.number,
                )
        except ConfigError as exc:
            return _render_form(
                request,
                user,
                kind=kind,
                module_type=module_type,
                mode="new",
                name=name,
                options=options,
                renditions=renditions,
                transcript=transcript,
                error=str(exc),
            )
        apply_database_settings()
        suffix = ""
        # A new archive starts on neutral placeholder branding: queue a rebuild
        # right away so automatic brand discovery from `church_url` replaces it
        # before sermons accumulate placeholder-branded pages.
        if (
            kind == "output"
            and module_type == "static_archive"
            and _enqueue_rebuild(queue, name) is not None
        ):
            suffix = " Archive rebuild queued."
        flash(request, f"Added {kind} {name} (v1).{suffix}")
        if request.headers.get("hx-request"):
            return Response(status_code=200, headers={"HX-Redirect": "/admin/inputs-outputs"})
        return redirect("/admin/inputs-outputs")

    @app.get("/admin/inputs-outputs/{module_id}/edit", response_class=HTMLResponse)
    def edit_module_form(request: Request, module_id: int, user: Admin) -> Response:
        with readers() as session:
            repo = ModuleConfigRepository(session)
            try:
                mod = repo.get(module_id)
                ver = repo.current_version(module_id)
            except KeyError:
                return PlainTextResponse("module not found", status_code=404)
            kind: Literal["input", "output"] = "input" if mod.kind == "input" else "output"
            return _render_form(
                request,
                user,
                kind=kind,
                module_type=mod.module_type,
                mode="edit",
                module_id=mod.id,
                name=mod.name,
                options=dict(ver.options),
                renditions=tuple(ver.renditions),
                transcript=ver.transcript,
                has_ciphertext=ver.secrets_ciphertext is not None,
            )

    @app.post("/admin/inputs-outputs/{module_id}/edit", response_class=HTMLResponse)
    async def save_module_edit(request: Request, module_id: int, user: Admin) -> Response:
        form = await request.form()
        with readers() as session:
            repo = ModuleConfigRepository(session)
            try:
                mod = repo.get(module_id)
                prev = repo.current_version(module_id)
            except KeyError:
                return PlainTextResponse("module not found", status_code=404)
            kind: Literal["input", "output"] = "input" if mod.kind == "input" else "output"
            module_type = mod.module_type
            name = mod.name
            prev_options = dict(prev.options)
            has_ciphertext = prev.secrets_ciphertext is not None

        renditions = tuple(str(r) for r in form.getlist("renditions"))
        transcript = bool(form.get("transcript"))
        options, new_secrets, clear_secrets, err, field_errors = parse_form_options(
            module_type, form, existing_options=prev_options
        )
        if kind == "output":
            renditions = _effective_output_renditions(
                module_type, renditions, options, previous_options=prev_options
            )
        if not err and kind == "output":
            err = _validate_output_invariants(name, module_type, options, renditions, transcript)
        if not err:
            asset_files = await _extract_asset_files(module_type, form)
            err = apply_asset_uploads(
                module_type,
                form=form,
                files=asset_files,
                options=options,
                existing_options=prev_options,
                data_dir=config.data_dir,
            )
        if err:
            return _render_form(
                request,
                user,
                kind=kind,
                module_type=module_type,
                mode="edit",
                module_id=module_id,
                name=name,
                options=options or prev_options,
                renditions=renditions,
                transcript=transcript,
                has_ciphertext=has_ciphertext,
                error=err,
                field_errors=field_errors,
            )
        try:
            with sessions.begin() as session:
                ver = save_module_version(
                    session,
                    module_id,
                    options=options,
                    new_secrets=new_secrets,
                    clear_secrets=clear_secrets,
                    renditions=renditions if kind == "output" else None,
                    transcript=transcript if kind == "output" else None,
                    created_by=user.id,
                )
                audit(
                    session,
                    user,
                    "module.update",
                    f"{kind}:{name}",
                    version=ver.number,
                    secrets_updated=sorted(new_secrets),
                    secrets_cleared=sorted(clear_secrets),
                )
        except ConfigError as exc:
            return _render_form(
                request,
                user,
                kind=kind,
                module_type=module_type,
                mode="edit",
                module_id=module_id,
                name=name,
                options=options,
                renditions=renditions,
                transcript=transcript,
                has_ciphertext=has_ciphertext,
                error=str(exc),
            )
        apply_database_settings()
        rebuild_enqueued = False
        if module_type == "static_archive" and mod.enabled:
            bool_fields = _branding_bool_fields()

            def branding_value(values: Any, field: str) -> Any:
                value = values.get(field)
                if value is None and field in bool_fields:
                    return False
                return value

            branding_changed = any(
                branding_value(prev_options, field) != branding_value(options, field)
                for field in BRANDING_FIELDS
            )
            if branding_changed:
                rebuild_enqueued = _enqueue_rebuild(queue, name) is not None
        flash(
            request,
            f"Saved {name} as v{ver.number}."
            + (" Archive rebuild queued." if rebuild_enqueued else ""),
        )
        if request.headers.get("hx-request"):
            return Response(status_code=200, headers={"HX-Redirect": "/admin/inputs-outputs"})
        return redirect("/admin/inputs-outputs")

    async def _test_unsaved(
        request: Request, user: CurrentUser, *, module_id: int | None
    ) -> HTMLResponse:
        form = await request.form()
        existing_options: dict[str, Any] = {}
        existing_vid: int | None = None
        if module_id is not None:
            with readers() as session:
                repo = ModuleConfigRepository(session)
                mod = repo.get(module_id)
                ver = repo.current_version(module_id)
                kind: Literal["input", "output"] = "input" if mod.kind == "input" else "output"
                module_type = mod.module_type
                name = mod.name
                existing_options = dict(ver.options)
                existing_vid = ver.id
        else:
            kind_raw = str(form.get("kind", "output")).strip()
            kind = "input" if kind_raw == "input" else "output"
            module_type = str(form.get("module_type", "")).strip()
            name = str(form.get("name", "")).strip() or "test"

        renditions = tuple(str(r) for r in form.getlist("renditions"))
        transcript = bool(form.get("transcript"))
        options, new_secrets, _, err, _ = parse_form_options(
            module_type, form, existing_options=existing_options
        )
        if kind == "output":
            renditions = _effective_output_renditions(
                module_type, renditions, options, previous_options=existing_options
            )
        if err:
            result = CheckResult(False, err)
            return render(request, "_check_result.html", {"result": result}, user=user)

        candidate, resolver = build_candidate_for_test(
            kind,
            name,
            module_type,
            options,
            new_secrets,
            renditions=renditions,
            transcript=transcript,
            existing_version_id=existing_vid,
            base_resolver=make_secret_resolver(readers),
        )

        def check_fn() -> CheckResult:
            if isinstance(candidate, OutputConfig):
                module: object = build_output(
                    candidate, timezone=config.timezone, resolver=resolver, data_dir=config.data_dir
                )
            else:
                module = build_input(candidate, resolver=resolver)
            if not isinstance(module, ConnectionCheck):
                return CheckResult(False, "No test available.")
            return module.check()

        result = await asyncio.to_thread(run_check, check_fn)
        # Redact any newly submitted (unsaved) secrets too.
        extra_secrets = [v for v in new_secrets.values() if v]
        if extra_secrets:
            result = CheckResult(result.ok, redact(result.message, extra_secrets))
        with sessions.begin() as session:
            audit(session, user, "module.test", f"{kind}:{name}", ok=result.ok)
        return render(request, "_check_result.html", {"result": result}, user=user)

    @app.post("/admin/inputs-outputs/test", response_class=HTMLResponse)
    async def test_new_module(request: Request, user: Admin) -> HTMLResponse:
        return await _test_unsaved(request, user, module_id=None)

    @app.post("/admin/inputs-outputs/{module_id}/test", response_class=HTMLResponse)
    async def test_existing_module(request: Request, module_id: int, user: Admin) -> HTMLResponse:
        return await _test_unsaved(request, user, module_id=module_id)

    @app.post("/admin/inputs-outputs/{module_id}/rebuild")
    def rebuild_archive(request: Request, module_id: int, user: Admin) -> Response:
        """Manually enqueue a lightweight rebuild for an enabled static archive output."""
        with readers() as session:
            repo = ModuleConfigRepository(session)
            try:
                mod = repo.get(module_id)
            except KeyError:
                return PlainTextResponse("module not found", status_code=404)
            if mod.module_type != "static_archive" or mod.kind != "output":
                return PlainTextResponse("not a static archive output", status_code=400)
            if not mod.enabled:
                flash(request, f"Enable {mod.name} before rebuilding the archive.")
                return redirect("/admin/inputs-outputs")
            name = mod.name
        job_id = _enqueue_rebuild(queue, name)
        with sessions.begin() as session:
            audit(session, user, "module.rebuild", f"output:{name}", queued=job_id is not None)
        if job_id is None:
            flash(request, f"A rebuild of {name} is already queued.")
        else:
            flash(
                request,
                f"Rebuilding {name}: pages, theme, and indexes regenerate without "
                "re-uploading sermon audio.",
            )
        return redirect("/admin/inputs-outputs")

    @app.post("/admin/inputs-outputs/{module_id}/toggle")
    def toggle_module(request: Request, module_id: int, user: Admin) -> Response:
        with sessions.begin() as session:
            repo = ModuleConfigRepository(session)
            try:
                mod = repo.get(module_id)
            except KeyError:
                return PlainTextResponse("module not found", status_code=404)
            new_state = not mod.enabled
            repo.set_enabled(module_id, new_state)
            audit(
                session,
                user,
                "module.enable" if new_state else "module.disable",
                f"{mod.kind}:{mod.name}",
            )
            name = mod.name
        apply_database_settings()
        flash(request, f"{'Enabled' if new_state else 'Disabled'} {name}.")
        return redirect("/admin/inputs-outputs")

    @app.post("/admin/inputs-outputs/{module_id}/remove")
    def remove_module(request: Request, module_id: int, user: Admin) -> Response:
        with sessions.begin() as session:
            repo = ModuleConfigRepository(session)
            try:
                mod = repo.get(module_id)
            except KeyError:
                return PlainTextResponse("module not found", status_code=404)
            repo.soft_delete(module_id)
            audit(session, user, "module.remove", f"{mod.kind}:{mod.name}")
            name = mod.name
        apply_database_settings()
        flash(request, f"Removed {name}. Its configuration history was kept.")
        return redirect("/admin/inputs-outputs")

    @app.get("/admin/inputs-outputs/{module_id}/history", response_class=HTMLResponse)
    def module_history(request: Request, module_id: int, user: Admin) -> Response:
        with readers() as session:
            repo = ModuleConfigRepository(session)
            try:
                mod = repo.get(module_id)
            except KeyError:
                return PlainTextResponse("module not found", status_code=404)
            all_versions = repo.versions(module_id)
            by_id = {v.id: v.number for v in all_versions}
            rows = [
                {
                    "id": v.id,
                    "number": v.number,
                    "is_current": v.id == mod.current_version_id,
                    "source": SOURCE_LABELS.get(v.source, v.source),
                    "restored_from": (
                        by_id.get(v.restored_from_version_id)
                        if v.restored_from_version_id
                        else None
                    ),
                    "created_at": v.created_at,
                    "last_worked_at": v.last_worked_at,
                    "options": [(k, fmt(val)) for k, val in sorted(mask(v.options).items())],
                    "renditions": tuple(v.renditions),
                    "transcript": v.transcript,
                }
                for v in all_versions
            ]
            return render(
                request,
                "admin_module_history.html",
                {
                    "module": {
                        "id": mod.id,
                        "kind": mod.kind,
                        "name": mod.name,
                        "type_label": _type_label(mod.kind, mod.module_type),
                        "enabled": mod.enabled,
                    },
                    "versions": rows,
                },
                user=user,
            )

    @app.post("/admin/inputs-outputs/{module_id}/restore/{version_id}")
    def restore_version(request: Request, module_id: int, version_id: int, user: Admin) -> Response:
        try:
            with sessions.begin() as session:
                repo = ModuleConfigRepository(session)
                mod = repo.get(module_id)
                target = repo.get_version(version_id)
                if mod.kind == "output":
                    err = _validate_output_invariants(
                        mod.name,
                        mod.module_type,
                        dict(target.options),
                        tuple(target.renditions),
                        target.transcript,
                    )
                    if err:
                        raise ConfigError(f"Cannot restore v{target.number}: {err}")
                new_ver = restore_module_version(session, module_id, version_id, created_by=user.id)
                if mod.deleted_at is not None:
                    mod.deleted_at = None
                    mod.enabled = True
                audit(
                    session,
                    user,
                    "module.restore",
                    f"{mod.kind}:{mod.name}",
                    from_version=target.number,
                    to_version=new_ver.number,
                )
                from_num, to_num = target.number, new_ver.number
                mod_type = mod.module_type
                mod_kind = mod.kind
                mod_name = mod.name
                mod_enabled = mod.enabled
        except (KeyError, ConfigError) as exc:
            flash(request, str(exc), category="error")
            return redirect(f"/admin/inputs-outputs/{module_id}/history")
        apply_database_settings()
        suffix = ""
        if (
            mod_type == "static_archive"
            and mod_kind == "output"
            and mod_enabled
            and _enqueue_rebuild(queue, mod_name) is not None
        ):
            suffix = " Archive rebuild queued."
        flash(request, f"Restored v{from_num} as v{to_num}.{suffix}")
        return redirect(f"/admin/inputs-outputs/{module_id}/history")
