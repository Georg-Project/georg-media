# SPDX-License-Identifier: AGPL-3.0-only
"""Repositories: the only code that reads and writes the editorial tables.

Each repository wraps a caller-owned `Session`; the caller decides the transaction
boundaries (use `georg.db.session_factory`, whose sessions begin `IMMEDIATE`).
"""

import hashlib
import json
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from georg.core.errors import GeorgError
from georg.core.types import (
    ArtifactRef,
    ExternalRef,
    SermonMetadata,
    ServiceBoundaries,
    SourceItem,
)
from georg.core.types import (
    SourcePart as SourcePartValue,
)
from georg.db.models import (
    ARTIFACT_KINDS,
    INSTANCE_STATES,
    MODULE_KINDS,
    MODULE_VERSION_SOURCES,
    USER_ROLES,
    ActivityEvent,
    Approval,
    Artifact,
    AuditLog,
    InstanceIdentity,
    ModuleConfig,
    ModuleConfigVersion,
    Publication,
    Sermon,
    SermonRevision,
    Service,
    SettingOverride,
    SourcePart,
    User,
)
from georg.db.types import utcnow


class RepositoryError(GeorgError):
    """A repository operation would break an invariant of the data model."""


class NotFoundError(RepositoryError, LookupError):
    pass


class ImmutableRevisionError(RepositoryError):
    pass


class NotCurrentRevisionError(RepositoryError):
    pass


def content_hash(
    boundaries: ServiceBoundaries, metadata: SermonMetadata, transcript_markdown: str | None
) -> str:
    """Hash of a revision's editorial content: boundaries, metadata, and transcript."""
    doc = {
        "boundaries": boundaries.model_dump(mode="json"),
        "metadata": metadata.model_dump(mode="json"),
        "transcript_markdown": transcript_markdown,
    }
    canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _get[T](session: Session, model: type[T], ident: int) -> T:
    obj = session.get(model, ident)
    if obj is None:
        raise NotFoundError(f"{model.__name__} {ident} not found")
    return obj


class IdentityRepository:
    """The instance's permanent church UUID, generated once and never changed."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def _row(self) -> InstanceIdentity:
        row = self.session.scalars(select(InstanceIdentity)).one_or_none()
        if row is None:
            row = InstanceIdentity(id=1, church_id=str(uuid.uuid4()))
            self.session.add(row)
            self.session.flush()
        return row

    def church_id(self) -> str:
        """The church's UUID; created on first read for databases that predate it."""
        return self._row().church_id

    def state(self) -> str:
        """'active', 'paused' (imported, awaiting `georg resume`), or 'frozen'
        (exported; discovery and publishing stopped for good)."""
        return self._row().state

    def set_state(self, state: str) -> None:
        if state not in INSTANCE_STATES:
            raise RepositoryError(f"unknown instance state {state!r}")
        self._row().state = state
        self.session.flush()

    def modules_seeded_at(self) -> datetime | None:
        return self.session.scalar(select(InstanceIdentity.modules_seeded_at).limit(1))

    def mark_modules_seeded(self, at: datetime | None = None) -> datetime:
        row = self._row()
        when = at or utcnow()
        row.modules_seeded_at = when
        self.session.flush()
        return when


class UserRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(
        self, username: str, password_hash: str, role: str, *, email: str | None = None
    ) -> User:
        _check_role(role)
        user = User(username=username, password_hash=password_hash, role=role, email=email)
        self.session.add(user)
        self.session.flush()
        return user

    def all(self) -> Sequence[User]:
        return self.session.scalars(select(User).order_by(User.username)).all()

    def active_admin_count(self) -> int:
        stmt = select(func.count()).where(User.role == "admin", User.disabled_at.is_(None))
        return int(self.session.scalar(stmt) or 0)

    def active_local_admin_count(self) -> int:
        stmt = select(func.count()).where(
            User.role == "admin", User.disabled_at.is_(None), User.password_hash != ""
        )
        return int(self.session.scalar(stmt) or 0)

    def set_role(self, user_id: int, role: str) -> User:
        _check_role(role)
        user = self.get(user_id)
        user.role = role
        return user

    def set_password(self, user_id: int, password_hash: str) -> User:
        user = self.get(user_id)
        user.password_hash = password_hash
        return user

    def set_email(self, user_id: int, email: str | None) -> User:
        user = self.get(user_id)
        user.email = email
        return user

    def set_disabled(self, user_id: int, at: datetime | None) -> User:
        """Disable the user from `at`, or enable them again with None."""
        user = self.get(user_id)
        user.disabled_at = at
        return user

    def record_login(self, user_id: int, at: datetime) -> None:
        self.get(user_id).last_login_at = at

    def get(self, user_id: int) -> User:
        return _get(self.session, User, user_id)

    def by_username(self, username: str) -> User | None:
        return self.session.scalars(select(User).where(User.username == username)).one_or_none()

    def by_external_id(self, external_id: str) -> User | None:
        return self.session.scalars(
            select(User).where(User.external_id == external_id)
        ).one_or_none()

    def by_email(self, email: str) -> User | None:
        """Some account with this address, preferring one not yet externally linked.

        Local accounts may share an email (the admin UI allows it), so this never
        raises on duplicates.
        """
        rows = self.session.scalars(select(User).where(User.email == email)).all()
        unlinked = [row for row in rows if row.external_id is None]
        if unlinked:
            return unlinked[0]
        return rows[0] if rows else None

    def _free_username(self, username: str) -> str:
        """`username`, or with a numeric suffix when a local account already has it."""
        candidate = username
        suffix = 2
        while self.by_username(candidate) is not None:
            candidate = f"{username}-{suffix}"
            suffix += 1
        return candidate

    def sync_external(
        self,
        external_id: str,
        username: str,
        role: str,
        *,
        display_name: str,
        email: str | None,
        preserve_password: bool = False,
        link_by_email: bool = True,
    ) -> User:
        """Create or update an assertion-backed user.

        An existing account is linked by its external id, else by email when
        `link_by_email` is true — but only when it is not linked to a different
        external identity already, so one external user inheriting another's email
        cannot take their account over. A linked account keeps its username and its
        disabled state. Password login is cleared unless `preserve_password` is true
        (used by OIDC, where local passwords are the permanent break-glass fallback).
        """
        _check_role(role)
        user = self.by_external_id(external_id)
        if user is None and email and link_by_email:
            candidate = self.by_email(email)
            if candidate is not None and candidate.external_id is None:
                user = candidate
        if user is None:
            user = User(
                username=self._free_username(username),
                password_hash="",
                external_id=external_id,
                role=role,
                email=email,
            )
            self.session.add(user)
        else:
            user.external_id = external_id
            if not preserve_password:
                user.password_hash = ""
            user.role = role
            user.email = email
        user.last_login_at = utcnow()
        self.session.flush()
        return user


def _check_role(role: str) -> None:
    if role not in USER_ROLES:
        raise RepositoryError(f"unknown role {role!r}")


class AuditRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(
        self,
        user_id: int | None,
        action: str,
        target: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> AuditLog:
        entry = AuditLog(user_id=user_id, action=action, target=target, detail=dict(detail or {}))
        self.session.add(entry)
        self.session.flush()
        return entry

    def recent(self, limit: int = 50) -> Sequence[AuditLog]:
        stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)
        return self.session.scalars(stmt).all()


class ActivityRepository:
    """The persistent activity log: what Georg did, newest first."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def record(
        self,
        kind: str,
        message: str,
        *,
        level: str = "info",
        service_id: int | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> ActivityEvent:
        event = ActivityEvent(
            kind=kind,
            level=level,
            service_id=service_id,
            message=message,
            detail=dict(detail or {}),
        )
        self.session.add(event)
        self.session.flush()
        return event

    def recent(
        self,
        limit: int = 200,
        *,
        kinds: Sequence[str] | None = None,
        errors_only: bool = False,
    ) -> Sequence[ActivityEvent]:
        stmt = select(ActivityEvent).order_by(ActivityEvent.id.desc()).limit(limit)
        if kinds:
            stmt = stmt.where(ActivityEvent.kind.in_(kinds))
        if errors_only:
            stmt = stmt.where(ActivityEvent.level == "error")
        return self.session.scalars(stmt).all()

    def count_before(self, cutoff: datetime) -> int:
        stmt = select(func.count()).select_from(ActivityEvent).where(ActivityEvent.at < cutoff)
        return int(self.session.scalar(stmt) or 0)

    def prune_before(self, cutoff: datetime) -> int:
        """Delete events older than `cutoff`; return how many."""
        rows = self.session.scalars(select(ActivityEvent).where(ActivityEvent.at < cutoff)).all()
        for row in rows:
            self.session.delete(row)
        self.session.flush()
        return len(rows)


class SettingsRepository:
    """Editable configuration overrides and reserved internal operational keys."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def all(self) -> Sequence[SettingOverride]:
        return self.session.scalars(select(SettingOverride).order_by(SettingOverride.key)).all()

    def values(self) -> dict[str, Any]:
        return {row.key: row.value for row in self.all()}

    def set(self, key: str, value: Any, user_id: int | None) -> SettingOverride:
        row = self.session.get(SettingOverride, key)
        if row is None:
            row = SettingOverride(key=key, value=value, updated_by=user_id)
            self.session.add(row)
        else:
            row.value = value
            row.updated_by = user_id
            row.updated_at = utcnow()
        self.session.flush()
        return row

    def delete(self, key: str) -> bool:
        row = self.session.get(SettingOverride, key)
        if row is None:
            return False
        self.session.delete(row)
        self.session.flush()
        return True


class ModuleConfigRepository:
    """Versioned input/output module configurations and their immutable history."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, module_id: int) -> ModuleConfig:
        return _get(self.session, ModuleConfig, module_id)

    def get_version(self, version_id: int) -> ModuleConfigVersion:
        return _get(self.session, ModuleConfigVersion, version_id)

    def by_name(self, kind: str, name: str) -> ModuleConfig | None:
        stmt = select(ModuleConfig).where(ModuleConfig.kind == kind, ModuleConfig.name == name)
        return self.session.scalars(stmt).one_or_none()

    def list_all(
        self, *, kind: str | None = None, include_deleted: bool = False
    ) -> Sequence[ModuleConfig]:
        stmt = select(ModuleConfig)
        if kind is not None:
            stmt = stmt.where(ModuleConfig.kind == kind)
        if not include_deleted:
            stmt = stmt.where(ModuleConfig.deleted_at.is_(None))
        stmt = stmt.order_by(ModuleConfig.kind, ModuleConfig.position, ModuleConfig.id)
        return self.session.scalars(stmt).all()

    def list_active(
        self, *, kind: str | None = None
    ) -> list[tuple[ModuleConfig, ModuleConfigVersion]]:
        """Enabled, non-deleted modules paired with their current version, in order."""
        stmt = (
            select(ModuleConfig, ModuleConfigVersion)
            .join(ModuleConfigVersion, ModuleConfig.current_version_id == ModuleConfigVersion.id)
            .where(ModuleConfig.deleted_at.is_(None), ModuleConfig.enabled.is_(True))
        )
        if kind is not None:
            stmt = stmt.where(ModuleConfig.kind == kind)
        stmt = stmt.order_by(ModuleConfig.kind, ModuleConfig.position, ModuleConfig.id)
        return [(row[0], row[1]) for row in self.session.execute(stmt).all()]

    def current_version(self, module_id: int) -> ModuleConfigVersion:
        module = self.get(module_id)
        if module.current_version_id is None:
            raise NotFoundError(f"ModuleConfig {module_id} has no current version")
        return self.get_version(module.current_version_id)

    def versions(self, module_id: int) -> Sequence[ModuleConfigVersion]:
        stmt = (
            select(ModuleConfigVersion)
            .where(ModuleConfigVersion.module_config_id == module_id)
            .order_by(ModuleConfigVersion.number.desc())
        )
        return self.session.scalars(stmt).all()

    def next_version_number(self, module_id: int) -> int:
        highest = self.session.scalar(
            select(func.max(ModuleConfigVersion.number)).where(
                ModuleConfigVersion.module_config_id == module_id
            )
        )
        return (highest or 0) + 1

    def create(
        self,
        kind: str,
        name: str,
        module_type: str,
        *,
        options: Mapping[str, Any],
        renditions: Sequence[str] = (),
        transcript: bool = False,
        secrets_ciphertext: bytes | None = None,
        source: str = "ui",
        created_by: int | None = None,
        enabled: bool = True,
        position: int | None = None,
    ) -> tuple[ModuleConfig, ModuleConfigVersion]:
        if kind not in MODULE_KINDS:
            raise RepositoryError(f"unknown module kind {kind!r}")
        if source not in MODULE_VERSION_SOURCES:
            raise RepositoryError(f"unknown version source {source!r}")
        if position is None:
            max_pos = self.session.scalar(
                select(func.max(ModuleConfig.position)).where(ModuleConfig.kind == kind)
            )
            position = 0 if max_pos is None else max_pos + 1
        module = ModuleConfig(
            kind=kind,
            name=name,
            module_type=module_type,
            enabled=enabled,
            position=position,
        )
        self.session.add(module)
        self.session.flush()
        version = ModuleConfigVersion(
            module_config_id=module.id,
            number=1,
            renditions=list(renditions),
            transcript=transcript,
            options=dict(options),
            secrets_ciphertext=secrets_ciphertext,
            source=source,
            created_by=created_by,
        )
        self.session.add(version)
        self.session.flush()
        module.current_version_id = version.id
        self.session.flush()
        return module, version

    def add_version(
        self,
        module_id: int,
        *,
        options: Mapping[str, Any],
        renditions: Sequence[str] = (),
        transcript: bool = False,
        secrets_ciphertext: bytes | None = None,
        source: str = "ui",
        created_by: int | None = None,
        restored_from_version_id: int | None = None,
        undelete: bool = False,
    ) -> ModuleConfigVersion:
        if source not in MODULE_VERSION_SOURCES:
            raise RepositoryError(f"unknown version source {source!r}")
        module = self.get(module_id)
        number = self.next_version_number(module_id)
        version = ModuleConfigVersion(
            module_config_id=module_id,
            number=number,
            renditions=list(renditions),
            transcript=transcript,
            options=dict(options),
            secrets_ciphertext=secrets_ciphertext,
            source=source,
            restored_from_version_id=restored_from_version_id,
            created_by=created_by,
        )
        self.session.add(version)
        self.session.flush()
        module.current_version_id = version.id
        module.updated_at = utcnow()
        if undelete and module.deleted_at is not None:
            module.deleted_at = None
        self.session.flush()
        return version

    def set_enabled(self, module_id: int, enabled: bool) -> ModuleConfig:
        module = self.get(module_id)
        module.enabled = enabled
        module.updated_at = utcnow()
        self.session.flush()
        return module

    def soft_delete(self, module_id: int) -> ModuleConfig:
        module = self.get(module_id)
        now = utcnow()
        module.deleted_at = now
        module.enabled = False
        module.updated_at = now
        self.session.flush()
        return module

    def stamp_worked(
        self,
        version_id: int,
        *,
        at: datetime | None = None,
        min_age: timedelta | None = None,
    ) -> bool:
        """Record that `version_id` succeeded in a real operation.

        When `min_age` is set (e.g. 10 minutes for input discovery polls), skip the
        write if `last_worked_at` is already newer than `at - min_age`. Returns True
        when the row was updated.
        """
        version = self.session.get(ModuleConfigVersion, version_id)
        if version is None:
            return False
        when = at or utcnow()
        if version.last_worked_at is not None:
            if when <= version.last_worked_at:
                return False
            if min_age is not None and (when - version.last_worked_at) < min_age:
                return False
        version.last_worked_at = when
        self.session.flush()
        return True

    def fingerprint_state(self) -> list[tuple[int, int | None, bool, str | None]]:
        """Compact snapshot of module config state for reload detection."""
        stmt = select(
            ModuleConfig.id,
            ModuleConfig.current_version_id,
            ModuleConfig.enabled,
            ModuleConfig.deleted_at,
        ).order_by(ModuleConfig.id)
        return [
            (row[0], row[1], row[2], row[3].isoformat() if row[3] is not None else None)
            for row in self.session.execute(stmt).all()
        ]


class ServiceRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, service_id: int) -> Service:
        return _get(self.session, Service, service_id)

    def newest_first(self, limit: int | None = None) -> Sequence[Service]:
        """Services by service date (undated last), then by discovery, newest first."""
        stmt = select(Service).order_by(
            Service.service_date.desc().nulls_last(),
            Service.discovered_at.desc(),
            Service.id.desc(),
        )
        return self.session.scalars(stmt.limit(limit)).all()

    def by_source(self, source_type: str, source_ref: str) -> Service | None:
        stmt = select(Service).where(
            Service.source_type == source_type, Service.source_ref == source_ref
        )
        return self.session.scalars(stmt).one_or_none()

    def add_discovered(self, item: SourceItem) -> tuple[Service, bool]:
        """Record a discovered recording once; return the service and whether it is new.

        Re-discovering the same `(source_type, source_ref)` returns the existing row
        unchanged, also when two processes discover it at the same time.
        """
        stmt = (
            sqlite_insert(Service)
            .values(
                source_type=item.source_type,
                source_ref=item.source_ref,
                title=item.title,
                service_date=item.service_date,
                recorded_at=item.recorded_at,
                url=item.url,
                hints=dict(item.hints),
            )
            .on_conflict_do_nothing(index_elements=["source_type", "source_ref"])
            .returning(Service.id)
        )
        new_id = self.session.execute(stmt).scalar_one_or_none()
        if new_id is None:
            existing = self.by_source(item.source_type, item.source_ref)
            assert existing is not None
            return existing, False
        service = self.get(new_id)
        for position, part in enumerate(item.parts):
            service.parts.append(_part_row(position, part))
        self.session.flush()
        return service, True

    @staticmethod
    def included_part_refs(service: Service) -> list[str]:
        return [part.ref for part in service.parts if part.included]

    def set_part_included(self, part_id: int, included: bool) -> SourcePart:
        part = _get(self.session, SourcePart, part_id)
        part.included = included
        self.session.flush()
        return part

    @staticmethod
    def to_source_item(service: Service) -> SourceItem:
        return SourceItem(
            source_type=service.source_type,
            source_ref=service.source_ref,
            parts=tuple(
                SourcePartValue(
                    ref=p.ref,
                    name=p.name,
                    size=p.size,
                    checksum=p.checksum,
                    modified_at=p.modified_at,
                    mime=p.mime,
                )
                for p in service.parts
            ),
            title=service.title,
            service_date=service.service_date,
            recorded_at=service.recorded_at,
            url=service.url,
            hints=service.hints,
        )


def _part_row(position: int, part: SourcePartValue) -> SourcePart:
    return SourcePart(
        position=position,
        ref=part.ref,
        name=part.name,
        size=part.size,
        checksum=part.checksum,
        modified_at=part.modified_at,
        mime=part.mime,
    )


class ArtifactRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(
        self,
        service_id: int,
        kind: str,
        ref: ArtifactRef,
        *,
        storage_key: str,
        produced_by_run_id: int | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> Artifact:
        if kind not in ARTIFACT_KINDS:
            raise RepositoryError(f"unknown artifact kind {kind!r}")
        artifact = Artifact(
            service_id=service_id,
            kind=kind,
            storage_key=storage_key,
            sha256=ref.sha256,
            size=ref.size,
            mime=ref.mime,
            duration_ms=ref.duration_ms,
            produced_by_run_id=produced_by_run_id,
            meta=dict(meta or {}),
        )
        self.session.add(artifact)
        self.session.flush()
        return artifact

    def get(self, artifact_id: int) -> Artifact:
        return _get(self.session, Artifact, artifact_id)

    def for_service(self, service_id: int, kind: str | None = None) -> Sequence[Artifact]:
        stmt = select(Artifact).where(Artifact.service_id == service_id)
        if kind is not None:
            stmt = stmt.where(Artifact.kind == kind)
        return self.session.scalars(stmt.order_by(Artifact.id)).all()


class SermonRepository:
    """Sermons, their immutable revisions, and approvals.

    A sermon is approved exactly when an approval exists for its current revision,
    so adding a revision after approval leaves the sermon unapproved.
    """

    def __init__(self, session: Session) -> None:
        self.session = session

    def create(self, service_id: int) -> Sermon:
        sermon = Sermon(service_id=service_id)
        self.session.add(sermon)
        self.session.flush()
        return sermon

    def create_additional(self, service_id: int, *, author: str) -> Sermon:
        """Create an independent additional sermon for a service.

        The first revision starts at the existing sermon's boundaries and recording
        parts (or, before processing, the whole known service duration), while its
        metadata and transcript are blank so the reviewer can treat it independently.
        """
        service = ServiceRepository(self.session).get(service_id)
        source_revision = next(
            (
                revision
                for sermon in self.for_service(service_id)
                if (revision := self.current_revision(sermon.id)) is not None
            ),
            None,
        )
        if source_revision is not None:
            boundaries = self.boundaries(source_revision)
            source_part_refs = list(source_revision.source_part_refs)
        elif service.duration_ms is not None and service.duration_ms > 0:
            boundaries = ServiceBoundaries(
                service_start_ms=0,
                sermon_start_ms=0,
                sermon_end_ms=service.duration_ms,
                service_end_ms=service.duration_ms,
            )
            source_part_refs = ServiceRepository.included_part_refs(service)
        else:
            raise RepositoryError(f"service {service_id} has no sermon or duration to copy")
        sermon = self.create(service_id)
        self.add_revision(
            sermon.id,
            author=author,
            boundaries=boundaries,
            metadata=SermonMetadata(),
            source_part_refs=source_part_refs,
        )
        return sermon

    def get(self, sermon_id: int) -> Sermon:
        return _get(self.session, Sermon, sermon_id)

    def for_service(self, service_id: int) -> Sequence[Sermon]:
        stmt = select(Sermon).where(Sermon.service_id == service_id).order_by(Sermon.id)
        return self.session.scalars(stmt).all()

    def revision(self, revision_id: int) -> SermonRevision:
        return _get(self.session, SermonRevision, revision_id)

    def revisions(self, sermon_id: int) -> Sequence[SermonRevision]:
        stmt = (
            select(SermonRevision)
            .where(SermonRevision.sermon_id == sermon_id)
            .order_by(SermonRevision.number)
        )
        return self.session.scalars(stmt).all()

    def current_revision(self, sermon_id: int) -> SermonRevision | None:
        sermon = self.get(sermon_id)
        if sermon.current_revision_id is None:
            return None
        return self.revision(sermon.current_revision_id)

    def add_revision(
        self,
        sermon_id: int,
        *,
        author: str,
        boundaries: ServiceBoundaries,
        metadata: SermonMetadata,
        transcript_markdown: str | None = None,
        field_origins: Mapping[str, str] | None = None,
        sermon_audio_artifact_id: int | None = None,
        source_part_refs: Sequence[str] | None = None,
    ) -> SermonRevision:
        """Insert a new revision, child of the current one, and make it current."""
        if author != "system" and not author.startswith("user:"):
            raise RepositoryError(f"author must be 'system' or 'user:<id>', not {author!r}")
        sermon = self.get(sermon_id)
        if source_part_refs is None:
            if sermon.current_revision_id is None:
                service = ServiceRepository(self.session).get(sermon.service_id)
                source_part_refs = ServiceRepository.included_part_refs(service)
            else:
                source_part_refs = self.revision(sermon.current_revision_id).source_part_refs
        last = self.session.scalar(
            select(func.max(SermonRevision.number)).where(SermonRevision.sermon_id == sermon_id)
        )
        revision = SermonRevision(
            sermon_id=sermon_id,
            parent_revision_id=sermon.current_revision_id,
            number=(last or 0) + 1,
            author=author,
            service_start_ms=boundaries.service_start_ms,
            sermon_start_ms=boundaries.sermon_start_ms,
            sermon_end_ms=boundaries.sermon_end_ms,
            service_end_ms=boundaries.service_end_ms,
            sermon_metadata=metadata.model_dump(mode="json"),
            transcript_markdown=transcript_markdown,
            sermon_audio_artifact_id=sermon_audio_artifact_id,
            field_origins=dict(field_origins or {}),
            source_part_refs=list(source_part_refs),
            content_hash=content_hash(boundaries, metadata, transcript_markdown),
        )
        self.session.add(revision)
        self.session.flush()
        sermon.current_revision_id = revision.id
        self.session.flush()
        return revision

    def restore(self, revision_id: int, *, author: str) -> SermonRevision:
        """Make an older revision's content current again, as a new revision."""
        old = self.revision(revision_id)
        sermon = self.get(old.sermon_id)
        service = ServiceRepository(self.session).get(sermon.service_id)
        current_refs = ServiceRepository.included_part_refs(service)
        if list(old.source_part_refs) != current_refs:
            parts = ", ".join(old.source_part_refs)
            raise RepositoryError(
                f"This revision was made from different recording parts ({parts}). "
                "Include the same parts and reprocess, or restore a newer revision."
            )
        return self.add_revision(
            old.sermon_id,
            author=author,
            boundaries=self.boundaries(old),
            metadata=self.metadata(old),
            transcript_markdown=old.transcript_markdown,
            field_origins=old.field_origins,
            sermon_audio_artifact_id=old.sermon_audio_artifact_id,
            source_part_refs=old.source_part_refs,
        )

    def attach_sermon_audio(self, revision_id: int, artifact_id: int) -> SermonRevision:
        """Record the sermon audio cut for this revision; allowed once per revision."""
        revision = self.revision(revision_id)
        if revision.sermon_audio_artifact_id is not None:
            raise ImmutableRevisionError(f"revision {revision_id} already has sermon audio")
        revision.sermon_audio_artifact_id = artifact_id
        self.session.flush()
        return revision

    def approve(self, revision_id: int, *, approved_by: int, note: str | None = None) -> Approval:
        revision = self.revision(revision_id)
        if self.get(revision.sermon_id).current_revision_id != revision_id:
            raise NotCurrentRevisionError(f"revision {revision_id} is not the current revision")
        approval = Approval(revision_id=revision_id, approved_by=approved_by, note=note)
        self.session.add(approval)
        self.session.flush()
        return approval

    def current_approval(self, sermon_id: int) -> Approval | None:
        stmt = (
            select(Approval)
            .join(Sermon, Sermon.current_revision_id == Approval.revision_id)
            .where(Sermon.id == sermon_id)
            .order_by(Approval.id.desc())
            .limit(1)
        )
        return self.session.scalars(stmt).first()

    def approvals(self, sermon_id: int) -> Sequence[Approval]:
        """Every approval of any of the sermon's revisions, oldest first."""
        stmt = (
            select(Approval)
            .join(SermonRevision, SermonRevision.id == Approval.revision_id)
            .where(SermonRevision.sermon_id == sermon_id)
            .order_by(Approval.id)
        )
        return self.session.scalars(stmt).all()

    def is_approved(self, sermon_id: int) -> bool:
        return self.current_approval(sermon_id) is not None

    def preacher_suggestions(
        self,
        service_date: date | None,
        *,
        recent_days: int,
        seeds: Sequence[str] = (),
        exclude_sermon_id: int | None = None,
    ) -> "PreacherChoices":
        """Preacher names to offer when reviewing a service on `service_date`.

        Names come from each other sermon's latest approved revision, else the revision
        it was last published from, else its current revision. `recent` holds preachers
        of sermons dated within `recent_days` of `service_date`; `others` the rest of the
        history, then the `seeds` not already listed. Each group is ordered by sermon
        count and then by latest date; names are trimmed and de-duplicated exactly.
        """
        rows = self.session.execute(
            select(Sermon.id, Sermon.current_revision_id, Service.service_date)
            .join(Service, Service.id == Sermon.service_id)
            .where(Sermon.current_revision_id.is_not(None))
        ).all()
        chosen: dict[int, int] = {
            sermon_id: revision_id for sermon_id, revision_id, _ in rows if revision_id is not None
        }
        published = self.session.execute(
            select(Publication.sermon_id, Publication.revision_id)
            .where(Publication.status == "published")
            .order_by(Publication.updated_at, Publication.id)
        ).all()
        approved = self.session.execute(
            select(SermonRevision.sermon_id, Approval.revision_id)
            .join(SermonRevision, SermonRevision.id == Approval.revision_id)
            .order_by(Approval.id)
        ).all()
        for sermon_id, revision_id in [*published, *approved]:
            if sermon_id in chosen:
                chosen[sermon_id] = revision_id
        if exclude_sermon_id is not None:
            chosen.pop(exclude_sermon_id, None)
        metadata: dict[int, dict[str, Any]] = dict(
            self.session.execute(
                select(SermonRevision.id, SermonRevision.sermon_metadata).where(
                    SermonRevision.id.in_(chosen.values())
                )
            ).all()
        )
        dates = {sermon_id: when for sermon_id, _, when in rows}
        recent: list[tuple[str, date | None]] = []
        rest: list[tuple[str, date | None]] = []
        for sermon_id, revision_id in chosen.items():
            meta = metadata.get(revision_id) or {}
            name = str(meta.get("preacher") or "").strip()
            if not name:
                continue
            raw = meta.get("service_date")
            when = date.fromisoformat(raw) if isinstance(raw, str) else dates[sermon_id]
            near = (
                service_date is not None
                and when is not None
                and abs((when - service_date).days) <= recent_days
            )
            (recent if near else rest).append((name, when))
        first = _by_count_then_date(recent)
        others = [n for n in _by_count_then_date(rest) if n not in first]
        for seed in seeds:
            name = seed.strip()
            if name and name not in first and name not in others:
                others.append(name)
        return PreacherChoices(first, others)

    @staticmethod
    def boundaries(revision: SermonRevision) -> ServiceBoundaries:
        return ServiceBoundaries(
            service_start_ms=revision.service_start_ms,
            sermon_start_ms=revision.sermon_start_ms,
            sermon_end_ms=revision.sermon_end_ms,
            service_end_ms=revision.service_end_ms,
        )

    @staticmethod
    def metadata(revision: SermonRevision) -> SermonMetadata:
        return SermonMetadata.model_validate(revision.sermon_metadata)


class PreacherChoices(NamedTuple):
    recent: list[str]
    others: list[str]

    @property
    def all(self) -> list[str]:
        return [*self.recent, *self.others]


def _by_count_then_date(entries: Sequence[tuple[str, date | None]]) -> list[str]:
    counts = Counter(name for name, _ in entries)
    latest: dict[str, date] = {}
    for name, when in entries:
        if when is not None and (name not in latest or when > latest[name]):
            latest[name] = when
    return sorted(counts, key=lambda n: (-counts[n], -latest.get(n, date.min).toordinal(), n))


class PublicationRepository:
    """One publication per (sermon, output target); retries update the same row."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, publication_id: int) -> Publication:
        return _get(self.session, Publication, publication_id)

    def find(self, sermon_id: int, target_name: str) -> Publication | None:
        stmt = select(Publication).where(
            Publication.sermon_id == sermon_id, Publication.target_name == target_name
        )
        return self.session.scalars(stmt).one_or_none()

    def for_sermon(self, sermon_id: int) -> Sequence[Publication]:
        stmt = select(Publication).where(Publication.sermon_id == sermon_id)
        return self.session.scalars(stmt.order_by(Publication.target_name)).all()

    def prepare(
        self, sermon_id: int, target_name: str, revision_id: int, publication_key: str
    ) -> Publication:
        """Create the publication, or point the existing one at `revision_id` again.

        The existing row keeps its publication key and external reference, so the
        output updates the object it created before.
        """
        revision = _get(self.session, SermonRevision, revision_id)
        if revision.sermon_id != sermon_id:
            raise RepositoryError(f"revision {revision_id} belongs to another sermon")
        now = utcnow()
        stmt = (
            sqlite_insert(Publication)
            .values(
                sermon_id=sermon_id,
                target_name=target_name,
                revision_id=revision_id,
                publication_key=publication_key,
                status="pending",
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["sermon_id", "target_name"],
                set_={
                    "revision_id": revision_id,
                    "status": "pending",
                    "last_error": None,
                    "updated_at": now,
                },
            )
            .returning(Publication.id)
        )
        publication_id = self.session.execute(stmt).scalar_one()
        publication = self.session.get(Publication, publication_id, populate_existing=True)
        assert publication is not None
        return publication

    def mark_publishing(self, publication_id: int) -> Publication:
        publication = self.get(publication_id)
        publication.status = "publishing"
        publication.attempts += 1
        self.session.flush()
        return publication

    def mark_published(self, publication_id: int, ref: ExternalRef) -> Publication:
        publication = self.get(publication_id)
        publication.status = "published"
        publication.published_revision_id = publication.revision_id
        publication.published_at = ref.written_at or utcnow()
        publication.external_id = ref.external_id
        publication.external_url = ref.url
        publication.last_error = None
        publication.conflict_fields = None
        publication.conflict_by = None
        publication.conflict_at = None
        self.session.flush()
        return publication

    def mark_conflict(
        self,
        publication_id: int,
        error: str,
        *,
        fields: Sequence[str],
        by: str | None,
        at: datetime | None,
    ) -> Publication:
        """The target was edited outside Georg: wait for a reviewer instead of retrying."""
        publication = self.get(publication_id)
        publication.status = "conflict"
        publication.last_error = error
        publication.conflict_fields = list(fields)
        publication.conflict_by = by
        publication.conflict_at = at
        self.session.flush()
        return publication

    def mark_failed(self, publication_id: int, error: str) -> Publication:
        publication = self.get(publication_id)
        publication.status = "failed"
        publication.last_error = error
        self.session.flush()
        return publication

    @staticmethod
    def external_ref(publication: Publication) -> ExternalRef | None:
        if publication.external_id is None:
            return None
        return ExternalRef(
            target=publication.target_name,
            external_id=publication.external_id,
            url=publication.external_url,
            written_at=publication.published_at,
        )
