# SPDX-License-Identifier: AGPL-3.0-only
"""Unguessable private full-service download links (ADR 0011 layer 2)."""

import logging
import re
import tempfile
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from georg.core.config import GeorgConfig, OutputConfig
from georg.core.errors import ModuleError
from georg.db.internal_settings import SERVICE_SHARE_SETTING_PREFIX
from georg.db.models import SettingOverride
from georg.db.repositories import (
    ActivityRepository,
    SermonRepository,
    ServiceRepository,
    SettingsRepository,
)
from georg.media.video import trim_service_video
from georg.pipeline.service import (
    INPUT_HINT,
    _build_static_archive_output,
    _parts_for_refs,
    fetch_service_media,
)

log = logging.getLogger(__name__)

PRIVATE_SERVICE_SHARE = "private_service_share"
SERVICE_SHARE_PROFILES = frozenset({"compact", "default"})


class _ShareSuperseded(Exception):
    pass


def service_share_setting_key(service_id: int) -> str:
    return f"{SERVICE_SHARE_SETTING_PREFIX}{service_id}"


def load_service_share(session: Session, service_id: int) -> dict[str, Any] | None:
    row = session.get(SettingOverride, service_share_setting_key(service_id))
    if row is None or not isinstance(row.value, dict):
        return None
    return dict(row.value)


def save_service_share(
    session: Session, service_id: int, state: dict[str, Any], user_id: int | None
) -> None:
    SettingsRepository(session).set(service_share_setting_key(service_id), state, user_id)


def delete_service_share(session: Session, service_id: int) -> None:
    SettingsRepository(session).delete(service_share_setting_key(service_id))


def static_archive_share_config(config: GeorgConfig) -> OutputConfig | None:
    """The first enabled static archive output eligible to hold private shares."""
    return next((output for output in config.outputs if output.type == "static_archive"), None)


def new_pending_share_state(
    *,
    output_name: str,
    profile: str,
    created_by: str,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    when = (created_at or datetime.now(UTC)).astimezone(UTC).isoformat()
    return {
        "output_name": output_name,
        "key": None,
        "url": None,
        "profile": profile,
        "size_bytes": None,
        "used_stream_copy": None,
        "created_at": when,
        "created_by": created_by,
        "status": "pending",
        "error": None,
    }


def _slug(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")[:60].rstrip("-") or "service"


def service_share_filename(
    service_date: object, title: str | None, occasion: str | None, fallback: str | None
) -> str:
    """The required `<date>-<slug>-service.mp4` download filename."""
    if hasattr(service_date, "isoformat"):
        date_part = str(service_date.isoformat())[:10]
    else:
        date_part = "undated"
    label = title or occasion or fallback or "service"
    return f"{date_part}-{_slug(label)}-service.mp4"


def _same_request(state: dict[str, Any] | None, created_at: str) -> bool:
    return (
        state is not None
        and state.get("status") == "pending"
        and state.get("created_at") == created_at
    )


def record_private_service_share_failure(
    sessions: sessionmaker[Session],
    service_id: int,
    created_at: str,
    error: BaseException,
    user_id: int | None,
) -> None:
    try:
        with sessions.begin() as session:
            state = load_service_share(session, service_id)
            if not _same_request(state, created_at):
                return
            assert state is not None
            save_service_share(
                session,
                service_id,
                {**state, "status": "failed", "error": f"{type(error).__name__}: {error}"},
                user_id,
            )
    except Exception:
        log.exception("service %d: could not record private-share failure", service_id)


def _delete_old_share(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    output_name: object,
    key: object,
    *,
    exclude: str,
) -> None:
    if not isinstance(output_name, str) or not isinstance(key, str) or not key or key == exclude:
        return
    try:
        output = _build_static_archive_output(config, sessions, output_name)
        output.revoke_service_share(key)
    except Exception as exc:
        raise ModuleError(
            "could not delete the replaced private service share "
            f"({type(exc).__name__}); the new link was not finalized",
            retryable=True,
        ) from exc


def run_private_service_share(
    config: GeorgConfig, sessions: sessionmaker[Session], payload: dict[str, Any]
) -> str:
    """Trim one service video and stream it to the configured private share key."""
    service_id = int(payload["service_id"])
    sermon_id = int(payload["sermon_id"])
    created_at = str(payload.get("created_at") or "")
    created_by_id = payload.get("created_by_id")
    user_id = created_by_id if isinstance(created_by_id, int) else None
    uploaded_key: str | None = None
    output = None
    try:
        with sessions() as session:
            service_repo = ServiceRepository(session)
            service = service_repo.get(service_id)
            if service.purged_at is not None:
                raise ModuleError(
                    f"service {service_id}: its files were removed by retention cleanup",
                    retryable=False,
                )
            sermons = SermonRepository(session)
            sermon = sermons.get(sermon_id)
            if sermon.service_id != service_id:
                raise ModuleError(f"sermon {sermon_id} does not belong to service {service_id}")
            revision_id = payload.get("revision_id")
            revision = (
                sermons.revision(int(revision_id))
                if isinstance(revision_id, int)
                else sermons.current_revision(sermon_id)
            )
            if revision is None or revision.sermon_id != sermon_id:
                raise ModuleError(f"sermon {sermon_id} has no usable revision", retryable=False)
            boundaries = sermons.boundaries(revision)
            metadata = sermons.metadata(revision)
            refs = list(revision.source_part_refs) or service_repo.included_part_refs(service)
            item = service_repo.to_source_item(service)
            included = _parts_for_refs(item, refs)
            input_name = service.hints.get(INPUT_HINT)
            output_name = str(payload.get("output_name") or "")
            if not output_name:
                share_output = static_archive_share_config(config)
                if share_output is None:
                    raise ModuleError("no enabled static_archive output", retryable=False)
                output_name = share_output.name
            filename = service_share_filename(
                metadata.service_date or service.service_date or service.recorded_at,
                metadata.title,
                metadata.occasion or metadata.series,
                service.title,
            )
            prior = load_service_share(session, service_id)
            if not _same_request(prior, created_at):
                raise _ShareSuperseded
            assert prior is not None
            old_output_name = prior.get("output_name")
            old_key = prior.get("key")
            profile = str(payload.get("profile") or "compact")
            if profile not in SERVICE_SHARE_PROFILES:
                raise ModuleError(f"unknown private download profile {profile!r}", retryable=False)

        output = _build_static_archive_output(config, sessions, output_name)
        work = config.data_dir / "work" / str(service_id)
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as temp:
            temp_dir = Path(temp)
            parts = fetch_service_media(
                config,
                sessions,
                service_id,
                item,
                included,
                input_name,
                temp_dir / "parts",
            )
            mp4_path = temp_dir / "service.mp4"
            trimmed = trim_service_video(
                parts,
                boundaries.service_start_ms,
                boundaries.service_end_ms,
                mp4_path,
                profile=profile,
            )
            uploaded_key, url = output.publish_service_share(mp4_path, filename)
            size_bytes = trimmed.size_bytes
            used_stream_copy = trimmed.used_stream_copy

        assert uploaded_key is not None
        with sessions() as session:
            if not _same_request(load_service_share(session, service_id), created_at):
                raise _ShareSuperseded
        _delete_old_share(config, sessions, old_output_name, old_key, exclude=uploaded_key)
        with sessions.begin() as session:
            current = load_service_share(session, service_id)
            if not _same_request(current, created_at):
                raise _ShareSuperseded
            assert current is not None
            ready = {
                **current,
                "output_name": output_name,
                "key": uploaded_key,
                "url": url,
                "profile": profile,
                "size_bytes": size_bytes,
                "used_stream_copy": used_stream_copy,
                "status": "ready",
                "error": None,
            }
            save_service_share(session, service_id, ready, user_id)
            ActivityRepository(session).record(
                "publish",
                "Private service download link created",
                service_id=service_id,
                detail={
                    "sermon_id": sermon_id,
                    "output": output_name,
                    "profile": profile,
                    "size_bytes": size_bytes,
                },
            )
        return url
    except _ShareSuperseded:
        if output is not None and uploaded_key is not None:
            try:
                output.revoke_service_share(uploaded_key)
            except Exception:
                log.warning("could not remove superseded private share %r", uploaded_key)
        return "superseded"
    except Exception:
        if uploaded_key is not None and output is not None:
            try:
                output.revoke_service_share(uploaded_key)
            except Exception:
                log.warning("could not remove incomplete private share %r", uploaded_key)
        raise


def revoke_private_service_share(
    config: GeorgConfig, sessions: sessionmaker[Session], service_id: int
) -> str | None:
    """Delete the stored object and clear the service's private-share state."""
    with sessions() as session:
        state = load_service_share(session, service_id)
    if state is None:
        return None
    output_name = state.get("output_name")
    key = state.get("key")
    if not isinstance(output_name, str) or not output_name:
        raise ModuleError("private service download link has no archive output", retryable=False)
    if isinstance(key, str) and key:
        output = _build_static_archive_output(config, sessions, output_name)
        output.revoke_service_share(key)
    with sessions.begin() as session:
        delete_service_share(session, service_id)
        ActivityRepository(session).record(
            "publish",
            "Private service download link revoked",
            service_id=service_id,
            detail={"output": output_name},
        )
    return key if isinstance(key, str) else None
