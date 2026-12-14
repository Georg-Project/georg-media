# SPDX-License-Identifier: AGPL-3.0-only
"""Database-backed overrides layered onto the TOML configuration.

This module only manipulates configuration values. Persistence lives in
`georg.db`; callers load the override rows, apply them here, and only then build
input, processor, or output modules.
"""

import json
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from georg.core.config import GeorgConfig
from georg.core.errors import ConfigError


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


def apply_overrides(config: GeorgConfig, overrides: Mapping[str, Any]) -> GeorgConfig:
    """Validate and return `config` with database override values applied."""
    data = config.model_dump(mode="json")
    for key, value in sorted(overrides.items()):
        parts = key.split(".")
        if len(parts) < 2:
            raise ConfigError(f"invalid setting override key {key!r}")
        try:
            # Outside module `options` tables the schema is closed, so the path
            # must already exist in the file-backed configuration (null included).
            if "options" not in parts:
                _at(data, parts)
            _put(data, parts, deepcopy(value))
        except ConfigError as exc:
            raise ConfigError(f"setting override {key!r}: {exc}") from None
    try:
        return GeorgConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"settings overrides make the configuration invalid: {exc}") from exc


def replace_config(target: GeorgConfig, source: GeorgConfig) -> None:
    """Copy `source`'s validated state into the shared `target` object.

    Georg's web and worker closures receive the config object when they are built.
    Copying the fields keeps those references live when database overrides change;
    the model itself remains immutable to ordinary callers.
    """
    for name in GeorgConfig.model_fields:
        object.__setattr__(target, name, getattr(source, name))


def fingerprint(overrides: Mapping[str, Any]) -> str:
    """Stable comparison value for a set of overrides."""
    return json.dumps(overrides, sort_keys=True, separators=(",", ":"), default=str)
