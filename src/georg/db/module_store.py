# SPDX-License-Identifier: AGPL-3.0-only
"""Database-backed input/output configuration assembly, TOML seeding, and secret resolution."""

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from georg.core.config import GeorgConfig, OutputConfig, resolve_secret
from georg.core.errors import ConfigError
from georg.core.secrets import (
    DB_SECRET_PLACEHOLDER,
    MODULE_SECRET_FIELDS,
    OIDC_AUTH_DB_SECRET_PREFIX,
    SECRETS_KEY_ENV,
    WP_AUTH_DB_SECRET_PREFIX,
    SecretBox,
    SecretResolver,
    load_secret_box,
    parse_db_secret_ref,
)
from georg.core.settings import (
    ModuleSnapshot,
    apply_overrides,
    assemble_config,
    materialize_module_options,
)
from georg.db.engine import writer
from georg.db.internal_settings import is_internal_setting_key
from georg.db.marq_store import MARQ_SETTINGS_KEY
from georg.db.models import ModuleConfig, ModuleConfigVersion
from georg.db.oidc_auth_store import (
    OidcAuthRepository,
    oidc_auth_snapshot,
    seed_oidc_auth_from_toml,
    warn_if_oidc_auth_toml_differs,
)
from georg.db.repositories import IdentityRepository, ModuleConfigRepository, SettingsRepository
from georg.db.wordpress_auth_store import (
    WordPressAuthRepository,
    seed_wordpress_auth_from_toml,
    warn_if_wordpress_auth_toml_differs,
    wordpress_auth_snapshot,
)

log = logging.getLogger(__name__)


def _prepare_toml_module(
    kind: str,
    name: str,
    module_type: str,
    raw_options: Mapping[str, Any],
    box: SecretBox | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Split literal TOML secret values into `secrets` if a `SecretBox` is available."""
    clean = dict(raw_options)
    literals: dict[str, str] = {}
    for field in MODULE_SECRET_FIELDS.get(module_type, ()):
        val = clean.get(field)
        if (
            isinstance(val, str)
            and val
            and not val.startswith("env:")
            and val != DB_SECRET_PLACEHOLDER
        ):
            if box is not None:
                literals[field] = val
                clean[field] = DB_SECRET_PLACEHOLDER
            else:
                log.warning(
                    "TOML import: %s %r field %r contains a literal secret; "
                    "stored unencrypted because %s is not set",
                    kind,
                    name,
                    field,
                    SECRETS_KEY_ENV,
                )
    return clean, literals


def _insert_toml_module(
    session: Session,
    repo: ModuleConfigRepository,
    *,
    kind: str,
    name: str,
    module_type: str,
    options: Mapping[str, Any],
    renditions: Sequence[str] = (),
    transcript: bool = False,
    position: int,
    box: SecretBox | None,
) -> None:
    clean_options, literals = _prepare_toml_module(kind, name, module_type, options, box)
    if not literals:
        repo.create(
            kind,
            name,
            module_type,
            options=clean_options,
            renditions=renditions,
            transcript=transcript,
            source="toml_import",
            position=position,
        )
        return
    assert box is not None
    mod = ModuleConfig(
        kind=kind,
        name=name,
        module_type=module_type,
        enabled=True,
        position=position,
    )
    session.add(mod)
    session.flush()
    ciphertext = box.encrypt(literals, module_config_id=mod.id, version_number=1)
    repo.add_version(
        mod.id,
        options=clean_options,
        renditions=renditions,
        transcript=transcript,
        secrets_ciphertext=ciphertext,
        source="toml_import",
    )


def seed_modules_from_toml(
    file_config: GeorgConfig,
    session: Session,
    *,
    box: SecretBox | None = None,
) -> bool:
    """Import TOML inputs/outputs into `module_configs` once on first startup.

    Folds any pre-existing `inputs.*`/`outputs.*` rows from `setting_overrides` into
    version 1 and removes those migrated override rows. Literal secrets in TOML are
    encrypted into `secrets_ciphertext` when a `SecretBox` is available; otherwise a
    warning naming the field (never its value) is logged. Returns True if seeding ran.
    """
    identity = IdentityRepository(session)
    if identity.modules_seeded_at() is not None:
        _warn_if_toml_differs(file_config, session)
        return False

    active_box = box if box is not None else load_secret_box()
    settings_repo = SettingsRepository(session)
    overrides = {
        key: value
        for key, value in settings_repo.values().items()
        if key != MARQ_SETTINGS_KEY and not is_internal_setting_key(key)
    }
    module_overrides = {
        k: v for k, v in overrides.items() if k.startswith("inputs.") or k.startswith("outputs.")
    }
    merged = apply_overrides(file_config, module_overrides) if module_overrides else file_config

    dumped = merged.model_dump(mode="json")
    repo = ModuleConfigRepository(session)
    for pos, inp in enumerate(dumped["inputs"]):
        _insert_toml_module(
            session,
            repo,
            kind="input",
            name=inp["name"],
            module_type=inp["type"],
            options=dict(inp["options"]),
            position=pos,
            box=active_box,
        )
    for pos, out in enumerate(dumped["outputs"]):
        _insert_toml_module(
            session,
            repo,
            kind="output",
            name=out["name"],
            module_type=out["type"],
            options=dict(out["options"]),
            renditions=tuple(out["renditions"]),
            transcript=bool(out["transcript"]),
            position=pos,
            box=active_box,
        )
    for key in module_overrides:
        settings_repo.delete(key)
    identity.mark_modules_seeded()
    log.info(
        "imported %d input(s) and %d output(s) from TOML into module_configs",
        len(merged.inputs),
        len(merged.outputs),
    )
    return True


def _warn_if_toml_differs(file_config: GeorgConfig, session: Session) -> None:
    repo = ModuleConfigRepository(session)
    db_inputs = {m.name for m in repo.list_all(kind="input", include_deleted=True)}
    db_outputs = {m.name for m in repo.list_all(kind="output", include_deleted=True)}
    toml_inputs = {i.name for i in file_config.inputs}
    toml_outputs = {o.name for o in file_config.outputs}
    extra_inputs = sorted(toml_inputs - db_inputs)
    extra_outputs = sorted(toml_outputs - db_outputs)
    if extra_inputs or extra_outputs:
        log.warning(
            "TOML lists inputs/outputs not in database (ignored after initial import): "
            "inputs=%s outputs=%s",
            extra_inputs,
            extra_outputs,
        )


def active_module_snapshots(session: Session) -> list[ModuleSnapshot]:
    """Return active (enabled, non-deleted) DB module configs as core snapshots."""
    repo = ModuleConfigRepository(session)
    snapshots: list[ModuleSnapshot] = []
    for mod, ver in repo.list_active():
        kind: Literal["input", "output"] = "input" if mod.kind == "input" else "output"
        snapshots.append(
            ModuleSnapshot(
                kind=kind,
                name=mod.name,
                module_type=mod.module_type,
                version_id=ver.id,
                options=dict(ver.options),
                renditions=tuple(ver.renditions),
                transcript=ver.transcript,
            )
        )
    return snapshots


def output_config_version(session: Session, output_name: str, version_id: int) -> OutputConfig:
    """Reconstruct one immutable output version, even after later edits or disabling.

    Private share revocation must address the object location the link was written to,
    not whichever bucket or prefix the output configuration points at now.
    """
    repo = ModuleConfigRepository(session)
    module = repo.by_name("output", output_name)
    if module is None:
        raise ConfigError(f"no output named {output_name!r}")
    version = repo.get_version(version_id)
    if version.module_config_id != module.id:
        raise ConfigError(f"output version {version_id} does not belong to {output_name!r}")
    return OutputConfig(
        name=module.name,
        type=module.module_type,
        options=materialize_module_options(version.options, version.id),
        renditions=tuple(version.renditions),
        transcript=version.transcript,
        version_id=version.id,
    )


def config_fingerprint(session: Session) -> str:
    """Compute a reload fingerprint in one small read query."""
    rows = session.execute(
        text(
            "SELECT 'i' AS src, 'seeded' AS k, COALESCE(modules_seeded_at, '') AS v1, "
            "'' AS v2, '' AS v3 FROM instance_identity "
            "UNION ALL "
            "SELECT 's', key, CAST(value AS TEXT), '', '' FROM setting_overrides "
            "WHERE substr(key, 1, 14) != 'service_share:' "
            "UNION ALL "
            "SELECT 'm', CAST(id AS TEXT), COALESCE(CAST(current_version_id AS TEXT), ''), "
            "CAST(enabled AS TEXT), COALESCE(deleted_at, '') FROM module_configs "
            "UNION ALL "
            "SELECT 'w', 'seeded', COALESCE(seeded_at, ''), "
            "COALESCE(CAST(current_version_id AS TEXT), ''), '' FROM wordpress_auth_config "
            "UNION ALL "
            "SELECT 'o', 'seeded', COALESCE(seeded_at, ''), "
            "COALESCE(CAST(current_version_id AS TEXT), ''), '' FROM oidc_auth_config "
            "ORDER BY 1, 2"
        )
    ).all()
    payload = json.dumps([tuple(row) for row in rows], separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _modules_seeded(session: Session) -> bool:
    return IdentityRepository(session).modules_seeded_at() is not None


def _wordpress_auth_seeded(session: Session) -> bool:
    return WordPressAuthRepository(session).seeded_at() is not None


def _oidc_auth_seeded(session: Session) -> bool:
    return OidcAuthRepository(session).seeded_at() is not None


def _all_seeded(session: Session) -> bool:
    return (
        _modules_seeded(session) and _wordpress_auth_seeded(session) and _oidc_auth_seeded(session)
    )


def _ensure_seeded(file_config: GeorgConfig, sessions: sessionmaker[Session]) -> None:
    """Run one-time TOML seeding safely even when multiple processes start together."""
    with sessions() as session:
        if _all_seeded(session):
            warn_if_wordpress_auth_toml_differs(file_config, session)
            warn_if_oidc_auth_toml_differs(file_config, session)
            return
    bind = sessions.kw.get("bind")
    immediate_sessions = (
        sessionmaker(bind=writer(bind), expire_on_commit=False)
        if isinstance(bind, Engine)
        else sessions
    )
    try:
        with immediate_sessions.begin() as session:
            if not _modules_seeded(session):
                seed_modules_from_toml(file_config, session)
            if not _wordpress_auth_seeded(session):
                seed_wordpress_auth_from_toml(file_config, session)
            else:
                warn_if_wordpress_auth_toml_differs(file_config, session)
            if not _oidc_auth_seeded(session):
                seed_oidc_auth_from_toml(file_config, session)
            else:
                warn_if_oidc_auth_toml_differs(file_config, session)
    except (IntegrityError, OperationalError):
        with sessions() as session:
            if _all_seeded(session):
                return
        raise


def load_effective_config_if_changed(
    file_config: GeorgConfig,
    sessions: sessionmaker[Session],
    *,
    current_fingerprint: str | None,
    seed: bool = False,
) -> tuple[GeorgConfig, str] | None:
    """Return `(config, fingerprint)` only when the DB state differs from `current_fingerprint`."""
    if seed:
        _ensure_seeded(file_config, sessions)

    with sessions() as session:
        fp = config_fingerprint(session)
        if current_fingerprint is not None and fp == current_fingerprint:
            return None
        overrides = {
            key: value
            for key, value in SettingsRepository(session).values().items()
            if key != MARQ_SETTINGS_KEY and not is_internal_setting_key(key)
        }
        seeded = IdentityRepository(session).modules_seeded_at() is not None
        wordpress_auth = wordpress_auth_snapshot(session)
        oidc_auth = oidc_auth_snapshot(session)
        if seeded:
            snapshots = active_module_snapshots(session)
            return assemble_config(file_config, overrides, snapshots, wordpress_auth, oidc_auth), fp
        assembled = assemble_config(
            file_config, overrides, wordpress_auth=wordpress_auth, oidc_auth=oidc_auth
        )
        return assembled, fp


def load_effective_config(
    file_config: GeorgConfig,
    sessions: sessionmaker[Session],
    *,
    seed: bool = True,
) -> tuple[GeorgConfig, str]:
    """Load TOML + DB overrides + DB module configs and return `(config, fingerprint)`."""
    result = load_effective_config_if_changed(
        file_config, sessions, current_fingerprint=None, seed=seed
    )
    assert result is not None
    return result


def make_secret_resolver(
    sessions: sessionmaker[Session],
    *,
    box: SecretBox | None = None,
) -> SecretResolver:
    """Build a resolver for module and WordPress sign-in `dbsecret:` runtime tokens."""

    def resolve(value: str) -> str:
        wordpress_auth_ref = value.startswith(WP_AUTH_DB_SECRET_PREFIX)
        oidc_auth_ref = value.startswith(OIDC_AUTH_DB_SECRET_PREFIX)
        parsed = parse_db_secret_ref(value)
        if parsed is None:
            return resolve_secret(value)
        version_id, field = parsed
        if wordpress_auth_ref:
            with sessions() as session:
                wp_ver = WordPressAuthRepository(session).get_version(version_id)
                ciphertext = wp_ver.secrets_ciphertext
                number = wp_ver.number
            if ciphertext is None:
                raise ConfigError(
                    f"stored secret {field!r} for WordPress sign-in version {version_id} "
                    "is missing (re-enter it in Sign-in settings)"
                )
            active_box = box if box is not None else load_secret_box()
            if active_box is None:
                raise ConfigError(
                    f"cannot decrypt stored secret {field!r}: {SECRETS_KEY_ENV} is not set"
                )
            secrets = active_box.decrypt_wordpress_auth(ciphertext, version_number=number)
            if field not in secrets:
                raise ConfigError(
                    f"stored secret {field!r} not found in WordPress sign-in version {version_id}"
                )
            return secrets[field]

        if oidc_auth_ref:
            with sessions() as session:
                oidc_ver = OidcAuthRepository(session).get_version(version_id)
                ciphertext = oidc_ver.secrets_ciphertext
                number = oidc_ver.number
            if ciphertext is None:
                raise ConfigError(
                    f"stored secret {field!r} for OIDC sign-in version {version_id} "
                    "is missing (re-enter it in Sign-in settings)"
                )
            active_box = box if box is not None else load_secret_box()
            if active_box is None:
                raise ConfigError(
                    f"cannot decrypt stored secret {field!r}: {SECRETS_KEY_ENV} is not set"
                )
            secrets = active_box.decrypt_oidc_auth(ciphertext, version_number=number)
            if field not in secrets:
                raise ConfigError(
                    f"stored secret {field!r} not found in OIDC sign-in version {version_id}"
                )
            return secrets[field]

        with sessions() as session:
            module_ver = ModuleConfigRepository(session).get_version(version_id)
            ciphertext = module_ver.secrets_ciphertext
            module_config_id = module_ver.module_config_id
            number = module_ver.number
        if ciphertext is None:
            raise ConfigError(
                f"stored secret {field!r} for module version {version_id} is missing "
                "(re-enter it in Inputs & Outputs)"
            )
        active_box = box if box is not None else load_secret_box()
        if active_box is None:
            raise ConfigError(
                f"cannot decrypt stored secret {field!r}: {SECRETS_KEY_ENV} is not set"
            )
        secrets = active_box.decrypt(
            ciphertext, module_config_id=module_config_id, version_number=number
        )
        if field not in secrets:
            raise ConfigError(f"stored secret {field!r} not found in module version {version_id}")
        return secrets[field]

    return resolve


def _require_box(box: SecretBox | None) -> SecretBox:
    active = box if box is not None else load_secret_box()
    if active is None:
        raise ConfigError(
            f"storing secrets in the database requires {SECRETS_KEY_ENV} to be configured"
        )
    return active


def _decrypt_version_secrets(ver: ModuleConfigVersion, box: SecretBox | None) -> dict[str, str]:
    if ver.secrets_ciphertext is None:
        return {}
    return _require_box(box).decrypt(
        ver.secrets_ciphertext,
        module_config_id=ver.module_config_id,
        version_number=ver.number,
    )


def create_module_with_secrets(
    session: Session,
    *,
    kind: str,
    name: str,
    module_type: str,
    options: Mapping[str, Any],
    secrets: Mapping[str, str] | None = None,
    renditions: Sequence[str] = (),
    transcript: bool = False,
    created_by: int | None = None,
    enabled: bool = True,
    box: SecretBox | None = None,
) -> tuple[ModuleConfig, ModuleConfigVersion]:
    """Create a new module config and encrypt any supplied secret fields into version 1."""
    clean_options, secret_map = _split_secrets(module_type, options, dict(secrets or {}))
    repo = ModuleConfigRepository(session)
    if not secret_map:
        return repo.create(
            kind,
            name,
            module_type,
            options=clean_options,
            renditions=renditions,
            transcript=transcript,
            source="ui",
            created_by=created_by,
            enabled=enabled,
        )
    active_box = _require_box(box)
    # Create the module row first so we have its id for AAD = (module_config_id, 1).
    mod = ModuleConfig(
        kind=kind,
        name=name,
        module_type=module_type,
        enabled=enabled,
        position=len(repo.list_all(kind=kind, include_deleted=True)),
    )
    session.add(mod)
    session.flush()
    ciphertext = active_box.encrypt(secret_map, module_config_id=mod.id, version_number=1)
    ver = repo.add_version(
        mod.id,
        options=clean_options,
        renditions=renditions,
        transcript=transcript,
        secrets_ciphertext=ciphertext,
        source="ui",
        created_by=created_by,
    )
    return mod, ver


def save_module_version(
    session: Session,
    module_id: int,
    *,
    options: Mapping[str, Any],
    new_secrets: Mapping[str, str] | None = None,
    clear_secrets: Sequence[str] = (),
    renditions: Sequence[str] | None = None,
    transcript: bool | None = None,
    created_by: int | None = None,
    box: SecretBox | None = None,
) -> ModuleConfigVersion:
    """Create a new current version for `module_id`, preserving unedited stored secrets."""
    repo = ModuleConfigRepository(session)
    mod = repo.get(module_id)
    prev = repo.current_version(module_id)
    next_number = repo.next_version_number(module_id)

    prev_secrets = _decrypt_version_secrets(prev, box) if prev.secrets_ciphertext else {}
    merged_secrets = {k: v for k, v in prev_secrets.items() if k not in set(clear_secrets)}
    if new_secrets:
        for k, v in new_secrets.items():
            if v:
                merged_secrets[k] = v

    clean_options, merged_secrets = _split_secrets(mod.module_type, options, merged_secrets)
    for field in clear_secrets:
        if clean_options.get(field) == DB_SECRET_PLACEHOLDER:
            clean_options.pop(field, None)

    ciphertext = (
        _require_box(box).encrypt(
            merged_secrets, module_config_id=mod.id, version_number=next_number
        )
        if merged_secrets
        else None
    )
    return repo.add_version(
        mod.id,
        options=clean_options,
        renditions=prev.renditions if renditions is None else renditions,
        transcript=prev.transcript if transcript is None else transcript,
        secrets_ciphertext=ciphertext,
        source="ui",
        created_by=created_by,
    )


def restore_module_version(
    session: Session,
    module_id: int,
    target_version_id: int,
    *,
    created_by: int | None = None,
    box: SecretBox | None = None,
) -> ModuleConfigVersion:
    """Restore `target_version_id` by creating a new current version with identical config."""
    repo = ModuleConfigRepository(session)
    mod = repo.get(module_id)
    target = repo.get_version(target_version_id)
    if target.module_config_id != mod.id:
        raise ConfigError("target version does not belong to this module")
    next_number = repo.next_version_number(mod.id)
    ciphertext: bytes | None = None
    if target.secrets_ciphertext is not None:
        secrets = _decrypt_version_secrets(target, box)
        ciphertext = _require_box(box).encrypt(
            secrets, module_config_id=mod.id, version_number=next_number
        )
    return repo.add_version(
        mod.id,
        options=dict(target.options),
        renditions=target.renditions,
        transcript=target.transcript,
        secrets_ciphertext=ciphertext,
        source="restore",
        restored_from_version_id=target.id,
        created_by=created_by,
    )


def _split_secrets(
    module_type: str,
    options: Mapping[str, Any],
    secrets: Mapping[str, str],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Keep secret plaintext out of `options_json`; write `DB_SECRET_PLACEHOLDER` instead."""
    secret_fields = set(MODULE_SECRET_FIELDS.get(module_type, ()))
    clean = dict(options)
    secret_map = {k: v for k, v in secrets.items() if k in secret_fields and v}
    for field in secret_map:
        clean[field] = DB_SECRET_PLACEHOLDER
    for field in secret_fields:
        if field in secret_map or field not in clean:
            continue
        val = clean[field]
        if val is None or val == "" or val == DB_SECRET_PLACEHOLDER:
            continue
        if isinstance(val, str) and val.startswith("env:"):
            continue
        raise ConfigError(
            f"secret field {field!r} must be passed via secrets or an env: reference, "
            "not plaintext options"
        )
    return clean, secret_map
