# SPDX-License-Identifier: AGPL-3.0-only
"""Database-backed overrides layered onto the TOML configuration.

This module only manipulates configuration values. Persistence lives in
`georg.db`; callers load the override rows, apply them here, and only then build
input, processor, or output modules.
"""

import json
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from georg.core.config import GeorgConfig
from georg.core.errors import ConfigError
from georg.core.secrets import (
    DB_SECRET_PLACEHOLDER,
    db_secret_ref,
    oidc_auth_db_secret_ref,
    wp_auth_db_secret_ref,
)


@dataclass(frozen=True)
class ModuleSnapshot:
    """Active input or output configuration read from the database."""

    kind: Literal["input", "output"]
    name: str
    module_type: str
    version_id: int
    options: Mapping[str, Any]
    renditions: tuple[str, ...] = ()
    transcript: bool = False


@dataclass(frozen=True)
class WordPressAuthSnapshot:
    """WordPress sign-in state read from the singleton database tables."""

    version_id: int | None
    enabled: bool = False
    site_url: str | None = None
    key_id: str | None = None
    key_ref: str | None = None
    allow_insecure_http: bool = False


@dataclass(frozen=True)
class OidcAuthSnapshot:
    """OIDC sign-in state read from the singleton database tables."""

    version_id: int | None
    enabled: bool = False
    provider: str | None = None
    issuer_url: str | None = None
    client_id: str | None = None
    client_secret_ref: str | None = None
    org_id: str | None = None


def value_at(config: GeorgConfig, key: str) -> Any:
    """The JSON value at a setting key (`review.notify`, `outputs.site.options.status`)."""
    return value_at_data(config.model_dump(mode="json"), key)


def value_at_data(data: Mapping[str, Any], key: str) -> Any:
    """The JSON value at `key` in dumped configuration data."""
    return _at(data, key.split("."))


def _at(node: Any, parts: list[str]) -> Any:
    if not parts:
        return node
    part, rest = parts[0], parts[1:]
    if isinstance(node, list):
        found = next((item for item in node if item.get("name") == part), None)
        if found is None:
            raise ConfigError(f"no configured item named {part!r}")
        return _at(found, rest)
    if not isinstance(node, dict) or part not in node:
        raise ConfigError(f"unknown setting path segment {part!r}")
    return _at(node[part], rest)


def _put(node: Any, parts: list[str], value: Any) -> None:
    if len(parts) == 1:
        if not isinstance(node, dict):
            raise ConfigError("invalid setting path")
        node[parts[0]] = value
        return
    part, rest = parts[0], parts[1:]
    if isinstance(node, list):
        child = next((item for item in node if item.get("name") == part), None)
        if child is None:
            raise ConfigError(f"no configured item named {part!r}")
    elif isinstance(node, dict):
        child = node.get(part)
        if child is None and part == "sermon_transcriber":
            raise ConfigError("sermon_transcriber is not configured in the file")
    else:
        raise ConfigError("invalid setting path")
    if child is None:
        raise ConfigError(f"unknown setting path segment {part!r}")
    _put(child, rest, value)


def _removed_module(data: Mapping[str, Any], parts: list[str]) -> bool:
    """Whether an override belongs to a configured item no longer in the TOML file."""
    if len(parts) < 2:
        return False
    if parts[0] in ("inputs", "outputs", "renditions"):
        return not any(item.get("name") == parts[1] for item in data.get(parts[0], []))
    return (
        parts[0] == "processors"
        and parts[1] == "sermon_transcriber"
        and data["processors"].get("sermon_transcriber") is None
    )


def apply_overrides(config: GeorgConfig, overrides: Mapping[str, Any]) -> GeorgConfig:
    """Validate and return `config` with database override values applied."""
    data = config.model_dump(mode="json")
    for key, value in sorted(overrides.items()):
        parts = key.split(".")
        try:
            # Outside module `options` tables the schema is closed, so the path
            # must already exist in the file-backed configuration (null included).
            if "options" not in parts:
                _at(data, parts)
            _put(data, parts, deepcopy(value))
        except ConfigError as exc:
            if _removed_module(data, parts):
                continue
            raise ConfigError(f"setting override {key!r}: {exc}") from None
    try:
        return GeorgConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"settings overrides make the configuration invalid: {exc}") from exc


def materialize_module_options(options: Mapping[str, Any], version_id: int) -> dict[str, Any]:
    """Replace stored-secret placeholders with version-bound `dbsecret:` references."""
    out: dict[str, Any] = {}
    for key, value in options.items():
        if value == DB_SECRET_PLACEHOLDER:
            out[key] = db_secret_ref(version_id, key)
        else:
            out[key] = deepcopy(value)
    return out


def _wordpress_auth_data(snapshot: WordPressAuthSnapshot) -> dict[str, Any] | None:
    if snapshot.version_id is None:
        return None
    key = (
        wp_auth_db_secret_ref(snapshot.version_id)
        if snapshot.key_ref == DB_SECRET_PLACEHOLDER
        else snapshot.key_ref
    )
    missing = snapshot.site_url is None or snapshot.key_id is None or key is None
    if missing:
        if snapshot.enabled:
            raise ConfigError("database WordPress sign-in version is enabled but incomplete")
        return None
    return {
        "enabled": snapshot.enabled,
        "site_url": snapshot.site_url,
        "key_id": snapshot.key_id,
        "key": key,
        "allow_insecure_http": snapshot.allow_insecure_http,
        "version_id": snapshot.version_id,
    }


def _apply_wordpress_auth(
    config: GeorgConfig, snapshot: WordPressAuthSnapshot | None
) -> GeorgConfig:
    if snapshot is None:
        return config
    data = config.model_dump(mode="json")
    data["wordpress_auth"] = _wordpress_auth_data(snapshot)
    try:
        return GeorgConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"database WordPress sign-in config is invalid: {exc}") from exc


def _oidc_auth_data(snapshot: OidcAuthSnapshot) -> dict[str, Any] | None:
    if snapshot.version_id is None:
        return None
    secret = (
        oidc_auth_db_secret_ref(snapshot.version_id)
        if snapshot.client_secret_ref == DB_SECRET_PLACEHOLDER
        else snapshot.client_secret_ref
    )
    missing = snapshot.issuer_url is None or snapshot.client_id is None
    if missing:
        if snapshot.enabled:
            raise ConfigError("database OIDC sign-in version is enabled but incomplete")
        return None
    return {
        "enabled": snapshot.enabled,
        "provider": snapshot.provider,
        "issuer_url": snapshot.issuer_url,
        "client_id": snapshot.client_id,
        "client_secret": secret,
        "org_id": snapshot.org_id,
        "version_id": snapshot.version_id,
    }


def _apply_oidc_auth(config: GeorgConfig, snapshot: OidcAuthSnapshot | None) -> GeorgConfig:
    if snapshot is None:
        return config
    data = config.model_dump(mode="json")
    data["oidc_auth"] = _oidc_auth_data(snapshot)
    try:
        return GeorgConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"database OIDC sign-in config is invalid: {exc}") from exc


def _apply_auth(
    config: GeorgConfig,
    wordpress_auth: WordPressAuthSnapshot | None,
    oidc_auth: OidcAuthSnapshot | None,
) -> GeorgConfig:
    return _apply_oidc_auth(_apply_wordpress_auth(config, wordpress_auth), oidc_auth)


def assemble_config(
    config: GeorgConfig,
    overrides: Mapping[str, Any],
    modules: Sequence[ModuleSnapshot] | None = None,
    wordpress_auth: WordPressAuthSnapshot | None = None,
    oidc_auth: OidcAuthSnapshot | None = None,
) -> GeorgConfig:
    """Build the effective configuration from TOML, DB overrides, and DB module configs.

    When `modules` is None, TOML inputs/outputs are kept. When `modules` is provided,
    active DB module rows replace `config.inputs` and `config.outputs`, and any remaining
    `inputs.*`/`outputs.*` override keys are ignored. A `wordpress_auth` or `oidc_auth`
    snapshot replaces the matching TOML section; a snapshot with no current version
    disables it.
    """
    if modules is None:
        return _apply_auth(apply_overrides(config, overrides), wordpress_auth, oidc_auth)
    module_overrides = {
        k: v for k, v in overrides.items() if k.startswith("inputs.") or k.startswith("outputs.")
    }
    other_overrides = {k: v for k, v in overrides.items() if k not in module_overrides}
    base = apply_overrides(config, other_overrides)
    data = base.model_dump(mode="json")
    data["inputs"] = [
        {
            "name": m.name,
            "type": m.module_type,
            "options": materialize_module_options(m.options, m.version_id),
            "version_id": m.version_id,
        }
        for m in modules
        if m.kind == "input"
    ]
    data["outputs"] = [
        {
            "name": m.name,
            "type": m.module_type,
            "options": materialize_module_options(m.options, m.version_id),
            "renditions": list(m.renditions),
            "transcript": m.transcript,
            "version_id": m.version_id,
        }
        for m in modules
        if m.kind == "output"
    ]
    try:
        assembled = GeorgConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"database module configs make the configuration invalid: {exc}") from exc
    if not module_overrides:
        return _apply_auth(assembled, wordpress_auth, oidc_auth)
    present_inputs = {m.name for m in assembled.inputs}
    present_outputs = {m.name for m in assembled.outputs}
    applicable = {
        k: v
        for k, v in module_overrides.items()
        if (k.startswith("inputs.") and k.split(".")[1] in present_inputs)
        or (k.startswith("outputs.") and k.split(".")[1] in present_outputs)
    }
    if not applicable:
        return _apply_auth(assembled, wordpress_auth, oidc_auth)
    overridden = apply_overrides(assembled, applicable)
    overridden_inputs = {k.split(".")[1] for k in applicable if k.startswith("inputs.")}
    overridden_outputs = {k.split(".")[1] for k in applicable if k.startswith("outputs.")}
    for inp in overridden.inputs:
        if inp.name in overridden_inputs:
            object.__setattr__(inp, "version_id", None)
    for out in overridden.outputs:
        if out.name in overridden_outputs:
            object.__setattr__(out, "version_id", None)
    return _apply_auth(overridden, wordpress_auth, oidc_auth)


def replace_config(target: GeorgConfig, source: GeorgConfig) -> None:
    """Copy `source`'s validated state into the shared `target` object.

    Georg's web and worker closures receive the config object when they are built.
    Copying the fields keeps those references live when database overrides change;
    the model itself remains immutable to ordinary callers.
    """
    for name in GeorgConfig.model_fields:
        object.__setattr__(target, name, getattr(source, name))


def fingerprint(
    overrides: Mapping[str, Any],
    module_state: Sequence[tuple[int, int | None, bool, str | None]] | None = None,
) -> str:
    """Stable comparison value for overrides plus module configuration state."""
    payload: Any = overrides if module_state is None else {"o": overrides, "m": list(module_state)}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
