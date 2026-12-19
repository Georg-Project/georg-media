# SPDX-License-Identifier: AGPL-3.0-only
"""Admin routes for the legacy sermon import wizard (ADR 0007 §3.3, PR 4).

Everything is UI-only: an admin browses a same-bucket legacy prefix read-only or
pastes a small CSV of external audio URLs, edits every row, and commits. Commit
HEAD-verifies every included row before anything is enqueued; failed rows are
reported per row and nothing is written. The background job writes schema-v2
external-audio publication states idempotently and never touches the audio bytes.
"""

import asyncio
import re
from collections.abc import Callable
from datetime import date
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from sqlalchemy.orm import Session, sessionmaker

from georg.core.config import GeorgConfig
from georg.db.module_store import make_secret_resolver
from georg.db.repositories import AuditRepository
from georg.jobs.queue import JobQueue
from georg.modules.outputs.static_archive import StaticArchiveOutput
from georg.modules.outputs.static_archive.importing import (
    HttpHead,
    legacy_public_url,
    parse_csv_rows,
    parse_duration_ms,
    verify_audio_url,
)
from georg.modules.outputs.static_archive.render import short_hash, slugify
from georg.pipeline.registry import build_output
from georg.pipeline.service import IMPORT_LEGACY
from georg.web.auth import CurrentUser

PAGE_SIZE = 50

# Rebindable in tests: the production default performs a real HEAD request.
http_head: HttpHead | None = None


def _format_duration(duration_ms: int | None) -> str:
    if duration_ms is None:
        return ""
    seconds = duration_ms // 1000
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes}:{sec:02d}"


def _csv_legacy_id(url: str) -> str:
    stem = url.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    base = slugify(stem.replace("_", " "), max_length=40) or "sermon"
    return f"csv-{base}-{short_hash(url, 6)}"


def register_import_routes(
    app: FastAPI,
    *,
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    readers: sessionmaker[Session],
    admin_user: Callable[..., CurrentUser],
    render: Callable[..., HTMLResponse],
    redirect: Callable[[str], Response],
    flash: Callable[..., None],
    queue: JobQueue,
) -> None:
    """Register the legacy import wizard routes on `app`."""
    Admin = Annotated[CurrentUser, Depends(admin_user)]

    def build_archive(name: str) -> StaticArchiveOutput | None:
        target = next((o for o in config.outputs if o.name == name), None)
        if target is None or target.type != "static_archive":
            return None
        module = build_output(
            target,
            timezone=config.timezone,
            resolver=make_secret_resolver(readers),
            data_dir=config.data_dir,
        )
        return module if isinstance(module, StaticArchiveOutput) else None

    def managed_prefixes(module: StaticArchiveOutput) -> tuple[str, ...]:
        base = module.options.base
        return (
            f"{base}/assets/",
            f"{base}/_meta/",
            f"{base}/sermons/",
        )

    def blank_row(**overrides: Any) -> dict[str, Any]:
        row: dict[str, Any] = {
            "legacy_id": "",
            "key": "",
            "url": "",
            "date": "",
            "title": "",
            "preacher": "",
            "series": "",
            "scripture": "",
            "summary": "",
            "duration": "",
            "size": None,
            "include": True,
            "error": None,
            "source": "",
            "page_url": None,
        }
        row.update(overrides)
        return row

    def existing_rows(module: StaticArchiveOutput) -> list[dict[str, Any]]:
        rows = []
        for item in module.imported_legacy_sermons():
            rows.append(
                blank_row(
                    legacy_id=str(item["legacy_id"]),
                    key=str(item.get("key") or ""),
                    url=str(item.get("url") or ""),
                    date=str(item.get("service_date") or ""),
                    title=str(item.get("title") or ""),
                    preacher=str(item.get("preacher") or ""),
                    series=str(item.get("series") or ""),
                    scripture=str(item.get("scripture") or ""),
                    summary=str(item.get("summary") or ""),
                    duration=_format_duration(
                        item.get("duration_ms")
                        if isinstance(item.get("duration_ms"), int)
                        else None
                    ),
                    size=item.get("size") if isinstance(item.get("size"), int) else None,
                    include=False,
                    source="imported",
                    page_url=item.get("page_url"),
                )
            )
        return rows

    def browse_rows(
        module: StaticArchiveOutput, prefix: str, page: int
    ) -> tuple[list[dict[str, Any]], int, str | None]:
        """Rows for one page of legacy objects, the total count, or an error."""
        try:
            objects, total = module.list_legacy_audio(
                prefix, offset=(page - 1) * PAGE_SIZE, limit=PAGE_SIZE
            )
        except Exception as exc:
            return [], 0, f"Could not list {prefix!r}: {exc}"
        base = module.options.legacy_base_url
        rows = []
        for obj in objects:
            stem = obj.key.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            title = re.sub(r"[-_]+", " ", stem).strip()
            rows.append(
                blank_row(
                    legacy_id=obj.key,
                    key=obj.key,
                    url=legacy_public_url(base, obj.key) if base else "",
                    title=title,
                    size=obj.size,
                    source="browse",
                )
            )
        return rows, total, None

    def page_context(
        module: StaticArchiveOutput,
        name: str,
        *,
        prefix: str = "",
        page: int = 1,
        staged_rows: list[dict[str, Any]] | None = None,
        csv_error: str | None = None,
        commit_errors: dict[int, str] | None = None,
    ) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        browse: list[dict[str, Any]] = []
        total = 0
        browse_error: str | None = None
        legacy_base_missing = module.options.legacy_base_url is None
        if staged_rows is not None:
            # Re-rendering a submitted batch (failed verification or CSV preview):
            # the submission already contained every row the form displayed, so the
            # rows are exactly what the admin saw and edited, and error indexes line up.
            rows = list(staged_rows)
        else:
            try:
                rows = existing_rows(module)
            except Exception as exc:
                browse_error = f"Could not read already-imported sermons: {exc}"
            if prefix.strip():
                browse, total, browse_error = browse_rows(module, prefix.strip(), page)
                rows.extend(browse)
        if commit_errors:
            for index, message in commit_errors.items():
                if 0 <= index < len(rows):
                    rows[index]["error"] = message
        return {
            "output_name": name,
            "prefix": prefix,
            "page": page,
            "page_size": PAGE_SIZE,
            "browse_total": total,
            "browse_error": browse_error,
            "csv_error": csv_error,
            "rows": rows,
            "legacy_base_url": module.options.legacy_base_url,
            "legacy_base_missing": legacy_base_missing,
        }

    def wizard_page(request: Request, user: CurrentUser, name: str, **kwargs: Any) -> HTMLResponse:
        module = build_archive(name)
        if module is None:
            return PlainTextResponse("static archive output not found", status_code=404)  # type: ignore[return-value]
        status = kwargs.pop("status_code", 200)
        return render(
            request,
            "admin_import_legacy.html",
            page_context(module, name, **kwargs),
            user=user,
            status_code=status,
        )

    async def wizard_page_async(
        request: Request, user: CurrentUser, name: str, **kwargs: Any
    ) -> Response:
        # wizard_page's bucket scans are blocking object-store calls; async
        # handlers must not run them on the web event loop.
        return await asyncio.to_thread(wizard_page, request, user, name, **kwargs)

    @app.get("/admin/inputs-outputs/outputs/{name}/import-legacy", response_class=HTMLResponse)
    def import_wizard(
        request: Request, name: str, user: Admin, prefix: str = "", page: int = 1
    ) -> Response:
        if build_archive(name) is None:
            return PlainTextResponse("static archive output not found", status_code=404)
        return wizard_page(request, user, name, prefix=prefix, page=max(page, 1))

    def parse_commit_rows(form: Any) -> tuple[list[dict[str, Any]], dict[int, str]]:
        ids = [str(v) for v in form.getlist("row_legacy_id")]
        included = {str(v) for v in form.getlist("row_include")}
        rows: list[dict[str, Any]] = []
        errors: dict[int, str] = {}

        def values(field: str) -> list[str]:
            return [str(v) for v in form.getlist(field)]

        keys = values("row_key")
        urls = values("row_url")
        dates = values("row_date")
        titles = values("row_title")
        preachers = values("row_preacher")
        series_list = values("row_series")
        scriptures = values("row_scripture")
        summaries = values("row_summary")
        durations = values("row_duration")

        def at(column: list[str], index: int) -> str:
            return column[index].strip() if index < len(column) else ""

        for index, legacy_id in enumerate(ids):
            row = blank_row(
                legacy_id=legacy_id.strip(),
                key=at(keys, index),
                url=at(urls, index),
                date=at(dates, index),
                title=at(titles, index),
                preacher=at(preachers, index),
                series=at(series_list, index),
                scripture=at(scriptures, index),
                summary=at(summaries, index),
                duration=at(durations, index),
                include=str(index) in included,
                source="staged",
            )
            rows.append(row)
            if not row["include"]:
                continue
            if not row["legacy_id"]:
                errors[index] = "internal error: missing legacy id"
            elif not row["url"]:
                errors[index] = "audio URL is required"
            elif not row["title"]:
                errors[index] = "title is required"
            elif not row["date"]:
                errors[index] = "service date is required"
            else:
                try:
                    date.fromisoformat(row["date"])
                except ValueError:
                    errors[index] = f"service date {row['date']!r} must be YYYY-MM-DD"
                    continue
                try:
                    parse_duration_ms(row["duration"])
                except ValueError as exc:
                    errors[index] = str(exc).split(":", 1)[-1].strip()
        return rows, errors

    async def commit(request: Request, user: CurrentUser, name: str, form: Any) -> Response:
        module = build_archive(name)
        if module is None:
            return PlainTextResponse("static archive output not found", status_code=404)
        rows, errors = parse_commit_rows(form)
        verified: list[dict[str, Any]] = []
        if not errors and not any(row["include"] for row in rows):
            flash(request, "No rows selected for import.", level="error")
            return redirect(f"/admin/inputs-outputs/outputs/{name}/import-legacy")
        if not errors:
            prefixes = managed_prefixes(module)

            def verify(row: dict[str, Any]) -> tuple[int, str] | str:
                return verify_audio_url(row["url"], head_fn=http_head, managed_prefixes=prefixes)

            async def verify_all() -> list[tuple[int, str] | str | None]:
                return await asyncio.gather(
                    *(asyncio.to_thread(verify, row) if row["include"] else _none() for row in rows)
                )

            async def _none() -> None:
                return None

            results = await verify_all()
            for index, (row, result) in enumerate(zip(rows, results, strict=True)):
                if not row["include"]:
                    continue
                if isinstance(result, str) or result is None:
                    if isinstance(result, str):
                        errors[index] = result
                    continue
                size, mime = result
                legacy_id = row["legacy_id"]
                if legacy_id.startswith("pending-"):
                    # Placeholder id of a CSV row previewed without a URL: rekey it
                    # from the URL the admin entered, so the id only ever collides
                    # for rows that genuinely are the same recording.
                    legacy_id = _csv_legacy_id(row["url"])
                verified.append(
                    {
                        "legacy_id": legacy_id,
                        "service_date": row["date"],
                        "title": row["title"],
                        "url": row["url"],
                        "size": size,
                        "mime": mime,
                        "preacher": row["preacher"] or None,
                        "series": row["series"] or None,
                        "scripture": [s.strip() for s in row["scripture"].split(";") if s.strip()],
                        "summary": row["summary"] or None,
                        "duration_ms": parse_duration_ms(row["duration"]),
                        "key": row["key"] or None,
                    }
                )
        if errors:
            return await wizard_page_async(
                request,
                user,
                name,
                staged_rows=rows,
                commit_errors=errors,
                status_code=400,
            )
        payload = {"output": name, "items": verified}
        # Dedupe a resubmission of the latest queued batch only. Comparing against
        # older batches would drop legitimate restores: with batches A then B queued,
        # a third batch identical to A is a restore that must run after B, not a
        # duplicate. Import jobs are idempotent per sermon, so distinct batches for
        # one output running in sequence never duplicate or lose sermons.
        queued_imports = [
            job
            for job in queue.list(status="queued")
            if job.kind == IMPORT_LEGACY and job.payload.get("output") == name
        ]
        duplicate = bool(queued_imports) and queued_imports[-1].payload == payload
        job_id: int | None = None if duplicate else queue.enqueue(IMPORT_LEGACY, payload)
        with sessions.begin() as session:
            AuditRepository(session).add(
                user.id,
                "module.import_legacy",
                f"output:{name}",
                {"rows": len(verified), "queued": job_id is not None},
            )
        if job_id is None:
            flash(request, f"This exact import batch for {name} is already queued.")
        else:
            flash(
                request,
                f"Importing {len(verified)} legacy sermon(s) into {name}: metadata and "
                "archive pages update in the background; audio is never copied.",
            )
        return redirect(f"/admin/inputs-outputs/outputs/{name}/import-legacy")

    async def preview_csv(request: Request, user: CurrentUser, name: str, form: Any) -> Response:
        module = build_archive(name)
        if module is None:
            return PlainTextResponse("static archive output not found", status_code=404)
        text = str(form.get("csv_text") or "")
        upload = form.get("csv_file")
        filename = getattr(upload, "filename", None) if upload is not None else None
        if isinstance(filename, str) and filename:
            data = await upload.read(256 * 1024 + 1)
            if len(data) > 256 * 1024:
                return await wizard_page_async(
                    request,
                    user,
                    name,
                    csv_error="CSV file is larger than 256 KiB",
                    status_code=400,
                )
            text = data.decode("utf-8", errors="replace")
        parsed, parse_errors = parse_csv_rows(text)
        if parse_errors and not parsed:
            return await wizard_page_async(
                request, user, name, csv_error=" ".join(parse_errors), status_code=400
            )
        staged = []
        for position, csv_row in enumerate(parsed):
            if csv_row.url:
                row_id = _csv_legacy_id(csv_row.url)
            else:
                # No URL yet — the admin fills it in before commit. The id is
                # deterministic for the same CSV contents and position.
                seed = f"{position}:{csv_row.date}:{csv_row.title}"
                slug = slugify(csv_row.title, max_length=30) or "untitled"
                # Generated CSV ids always start with "csv-", so the "pending-"
                # placeholder prefix can never collide with a real import id.
                row_id = f"pending-{slug}-{short_hash(seed, 6)}"
            staged.append(
                blank_row(
                    legacy_id=row_id,
                    key="",
                    url=csv_row.url,
                    date=csv_row.date,
                    title=csv_row.title,
                    preacher=csv_row.preacher,
                    series=csv_row.series,
                    scripture=csv_row.scripture,
                    summary=csv_row.summary,
                    duration=csv_row.duration,
                    source="csv",
                )
            )
        if not staged:
            return await wizard_page_async(
                request,
                user,
                name,
                csv_error="No rows found in the CSV.",
                status_code=400,
            )
        csv_note = " ".join(parse_errors) if parse_errors else None
        return await wizard_page_async(request, user, name, staged_rows=staged, csv_error=csv_note)

    @app.post("/admin/inputs-outputs/outputs/{name}/import-legacy", response_class=HTMLResponse)
    async def import_wizard_post(request: Request, name: str, user: Admin) -> Response:
        form = await request.form()
        action = str(form.get("action", ""))
        if action == "preview_csv":
            return await preview_csv(request, user, name, form)
        if action == "commit":
            return await commit(request, user, name, form)
        return PlainTextResponse("unknown action", status_code=400)
