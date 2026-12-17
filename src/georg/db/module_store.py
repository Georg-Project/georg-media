# SPDX-License-Identifier: AGPL-3.0-only
"""Database-backed input/output configuration assembly, TOML seeding, and secret resolution."""

import logging
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from sqlalchemy.orm import Session, sessionmaker

from georg.core.config import GeorgConfig, resolve_secret
from georg.core.errors import ConfigError
from georg.core.secrets import (
    DB_SECRET_PLACEHOLDER,
    MODULE_SECRET_FIELDS,
    SECRETS_KEY_ENV,
    SecretBox,
    SecretResolver,
    load_secret_box,
    parse_db_secret_ref,
)
from georg.core.settings import (
    ModuleSnapshot,
    apply_overrides,
    assemble_config,
    fingerprint,
)
from georg.db.models import ModuleConfig, ModuleConfigVersion
from georg.db.repositories import IdentityRepository, ModuleConfigRepository, SettingsRepository

log = logging.getLogger(__name__)


def seed_modules_from_toml(file_config: GeorgConfig, session: Session) -> bool:
    """Import TOML inputs/outputs into `module_configs` once on first startup.

    Folds any pre-existing `inputs.*`/`outputs.*` rows from `setting_overrides` into
    version 1 and removes those migrated override rows. Returns True if seeding ran.
    """
    identity = IdentityRepository(session)
    if identity.modules_seeded_at() is not None:
        _warn_if_toml_differs(file_config, session)
        return False

    settings_repo = SettingsRepository(session)
    overrides = settings_repo.values()
    module_overrides = {
        k: v for k, v in overrides.items() if k.startswith("inputs.") or k.startswith("outputs.")
    }
    merged = apply_overrides(file_config, module_overrides) if module_overrides else file_config

    dumped = merged.model_dump(mode="json")
    repo = ModuleConfigRepository(session)
    for pos, inp in enumerate(dumped["inputs"]):
        repo.create(
            "input",
            inp["name"],
            inp["type"],
            options=dict(inp["options"]),
            source="toml_import",
            position=pos,
        )
    for pos, out in enumerate(dumped["outputs"]):
        repo.create(
            "output",
            out["name"],
            out["type"],
            options=dict(out["options"]),
            renditions=tuple(out["renditions"]),
            transcript=bool(out["transcript"]),
            source="toml_import",
            position=pos,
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


def load_effective_config(
    file_config: GeorgConfig,
    sessions: sessionmaker[Session],
    *,
    seed: bool = True,
) -> tuple[GeorgConfig, str]:
    """Load TOML + DB overrides + DB module configs and return `(config, fingerprint)`."""
    if seed:
        with sessions() as session:
            needs_seed = IdentityRepository(session).modules_seeded_at() is None
        if needs_seed:
            with sessions.begin() as session:
                seed_modules_from_toml(file_config, session)

    with sessions() as session:
        overrides = SettingsRepository(session).values()
        seeded = IdentityRepository(session).modules_seeded_at() is not None
        if seeded:
            snapshots = active_module_snapshots(session)
            state = ModuleConfigRepository(session).fingerprint_state()
            return assemble_config(file_config, overrides, snapshots), fingerprint(overrides, state)
        return apply_overrides(file_config, overrides), fingerprint(overrides)


def make_secret_resolver(
    sessions: sessionmaker[Session],
    *,
    box: SecretBox | None = None,
) -> SecretResolver:
    """Build a `SecretResolver` that decrypts `dbsecret:<version_id>:<field>` on demand."""

    def resolve(value: str) -> str:
        parsed = parse_db_secret_ref(value)
        if parsed is None:
            return resolve_secret(value)
        version_id, field = parsed
        with sessions() as session:
            ver = ModuleConfigRepository(session).get_version(version_id)
            ciphertext = ver.secrets_ciphertext
            module_config_id = ver.module_config_id
            number = ver.number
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
    return clean, secret_map
