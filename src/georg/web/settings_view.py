# SPDX-License-Identifier: AGPL-3.0-only
"""The effective configuration as read-only display sections, with secrets masked.

Masking works on the dumped configuration before anything is formatted: an "env:NAME"
reference becomes "env:NAME (set)" or "env:NAME (missing)", and any other value under a
key that looks secret becomes "(hidden)". Secret values never reach a template.
"""

import json
import os
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from types import UnionType
from typing import Any, Final, Literal, Union, get_args, get_origin

from georg.core.config import SECRET_PREFIX, GeorgConfig
from georg.core.errors import ConfigError
from georg.core.secrets import DB_SECRET_PREFIX, SecretResolver, is_db_secret_ref
from georg.core.settings import value_at_data
from georg.db.engine import DB_FILENAME

SECRET_KEY: Final = re.compile(r"password|secret|token|key|credential|private", re.IGNORECASE)
HIDDEN: Final = "(hidden)"
EMPTY: Final = "—"

Checkable = Callable[[str, str], bool]
"""(kind, module type) -> whether the module has a connection check."""


@dataclass(frozen=True)
class ModuleView:
    kind: str
    """"input", "output" or "processor"."""
    name: str
    type: str
    rows: list[tuple[str, str]]
    checkable: bool = False


@dataclass(frozen=True)
class SettingsSection:
    id: str
    title: str
    rows: list[tuple[str, str]] = field(default_factory=list)
    modules: list[ModuleView] = field(default_factory=list)
    check: str | None = None
    """Connection check id for the whole section (e.g. "smtp")."""


@dataclass(frozen=True)
class EditableSetting:
    """One database-overridable value shown with its file value and provenance."""

    key: str
    label: str
    kind: str
    value: Any
    file_value: Any
    overridden: bool
    nullable: bool = False
    choices: tuple[str, ...] = ()
    advanced: bool = True
    """Hidden until the user asks for advanced settings."""


def env_reference(value: str) -> str:
    name = value.removeprefix(SECRET_PREFIX)
    return f"{SECRET_PREFIX}{name} ({'set' if os.environ.get(name) else 'missing'})"


def mask(value: Any, key: str = "") -> Any:
    """`value` with every env reference described and every secret-looking key hidden."""
    if isinstance(value, str) and value.startswith(SECRET_PREFIX):
        return env_reference(value)
    if isinstance(value, str) and value.startswith(DB_SECRET_PREFIX):
        return "stored in Georg"
    if isinstance(value, Mapping):
        return {k: mask(v, str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        if SECRET_KEY.search(key) and any(not _is_reference(v) for v in value):
            return HIDDEN
        return [mask(v, key) for v in value]
    if SECRET_KEY.search(key) and value not in (None, ""):
        return HIDDEN
    return value


def _is_reference(value: object) -> bool:
    return isinstance(value, str) and (
        value.startswith(SECRET_PREFIX) or value.startswith(DB_SECRET_PREFIX)
    )


def secret_values(config: GeorgConfig, *, resolver: SecretResolver | None = None) -> list[str]:
    """Every value `mask` hides: resolved env/DB references and secret-looking literals.
    Used to redact connection check messages."""

    def walk(value: Any, key: str) -> Iterator[str]:
        if isinstance(value, str):
            if value.startswith(SECRET_PREFIX):
                resolved = os.environ.get(value.removeprefix(SECRET_PREFIX))
                if resolved:
                    yield resolved
            elif is_db_secret_ref(value):
                if resolver is not None:
                    try:
                        resolved = resolver(value)
                    except ConfigError:
                        resolved = ""
                    if resolved:
                        yield resolved
            elif SECRET_KEY.search(key):
                yield value
        elif isinstance(value, Mapping):
            for k, v in value.items():
                yield from walk(v, str(k))
        elif isinstance(value, list | tuple):
            for v in value:
                yield from walk(v, key)

    return list(walk(config.model_dump(mode="json"), ""))


def fmt(value: Any) -> str:
    if value is None or value == "" or value == [] or value == {}:
        return EMPTY
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list) and all(not isinstance(v, dict | list) for v in value):
        return ", ".join(fmt(v) for v in value)
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def rows(data: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Masked `data` as (label, text) rows; nested tables become dotted labels."""
    return _rows(mask(data), "")


def _rows(data: Mapping[str, Any], prefix: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for key, value in data.items():
        label = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            out += _rows(value, f"{label}.")
        else:
            out.append((label, fmt(value)))
    return out


def _rendition(spec: Mapping[str, Any]) -> str:
    rate = (
        f"CBR {spec['bitrate_kbps']} kbps"
        if spec.get("bitrate_kbps") is not None
        else f"VBR quality {spec['vbr_quality']}"
    )
    channels = "mono" if spec["channels"] == 1 else "stereo"
    return f"{spec['span']} span, {channels}, {spec['sample_rate']} Hz, {rate}"


def _annotated(rows: list[tuple[str, str]], label: str, reason: str) -> list[tuple[str, str]]:
    return [(k, f"{v} — {reason}" if k == label else v) for k, v in rows]


def settings_sections(config: GeorgConfig, checkable: Checkable) -> list[SettingsSection]:
    data = config.model_dump(mode="json")
    processors = data["processors"]
    review = dict(data["review"])
    smtp = review.pop("smtp")
    general = _annotated(
        rows({k: data[k] for k in ("instance", "data_dir", "timezone", "language")}),
        "data_dir",
        "server-only: deployment path",
    )
    general.insert(
        2,
        (
            "database",
            f"{config.data_dir / DB_FILENAME} — server-only: local SQLite database",
        ),
    )
    wordpress_auth = (
        [
            *rows(data["wordpress_auth"]),
            ("editable_in_georg", "no — server-only sign-in deployment switch"),
        ]
        if data.get("wordpress_auth")
        else [("wordpress_auth", "not configured — server-only sign-in deployment switch")]
    )
    return [
        SettingsSection("general", "Instance", general),
        SettingsSection("sign-in", "WordPress sign-in", wordpress_auth),
        SettingsSection(
            "inputs",
            "Inputs",
            modules=[
                ModuleView(
                    "input", i["name"], i["type"], rows(i["options"]), checkable("input", i["type"])
                )
                for i in data["inputs"]
            ],
        ),
        SettingsSection(
            "processors",
            "Processors",
            rows({k: v for k, v in processors.items() if not isinstance(v, dict | None)}),
            [
                ModuleView("processor", role, module["type"], rows(module["options"]))
                for role, module in processors.items()
                if isinstance(module, dict)
            ],
        ),
        SettingsSection(
            "renditions",
            "Renditions",
            [(r["name"], _rendition(r)) for r in data["renditions"]],
        ),
        SettingsSection(
            "outputs",
            "Outputs",
            modules=[
                ModuleView(
                    "output",
                    o["name"],
                    o["type"],
                    rows({"renditions": o["renditions"], "transcript": o["transcript"]})
                    + rows(o["options"]),
                    checkable("output", o["type"]),
                )
                for o in data["outputs"]
            ],
        ),
        SettingsSection("review", "Review", rows(review)),
        SettingsSection(
            "email",
            "Email (SMTP)",
            rows(smtp) if smtp else [("smtp", "not configured")],
            check="smtp" if smtp else None,
        ),
        SettingsSection("discovery", "Discovery", rows(data["discovery"])),
        SettingsSection("calendar", "Calendar", rows(data["calendar"])),
        SettingsSection(
            "idle",
            "Idle shutdown",
            _annotated(
                rows(
                    {
                        "idle_shutdown_minutes": data["idle_shutdown_minutes"],
                        "idle_shutdown_command": data["idle_shutdown_command"],
                    }
                ),
                "idle_shutdown_command",
                "server-only: host power-off command",
            ),
        ),
    ]


SERVER_OPTION: Final = re.compile(
    r"(^|\.)(base_url|rest_prefix|allow_insecure_http|api_key|key|key_id|credentials_file|key_file|"
    r"cache_dir|download_root|model_path|prompt_file|results_dir|timeout_s|attempts)$",
    re.IGNORECASE,
)
"""Connection, credential, and host-filesystem options stay server-only in phase 1."""


def _kind(value: Any) -> str | None:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int) and not isinstance(value, bool):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "text"
    return None


def _leaves(value: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, Mapping):
        for k, v in value.items():
            yield from _leaves(v, f"{prefix}.{k}" if prefix else str(k))
    elif not isinstance(value, list):
        yield prefix, value


def _annotation_kind(annotation: Any) -> tuple[str | None, bool]:
    """(scalar input kind, nullable) for a pydantic field annotation."""
    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        args = [a for a in get_args(annotation) if a is not type(None)]
        nullable = len(args) != len(get_args(annotation))
        if len(args) != 1:
            return None, nullable
        kind, _ = _annotation_kind(args[0])
        return kind, nullable
    if origin is Literal:
        literal_args = get_args(annotation)
        return (_kind(literal_args[0]) if literal_args else None), False
    return _kind(annotation() if annotation in (bool, int, float, str) else None), False


def _scalar_options(model: type[Any], raw: Mapping[str, Any]) -> dict[str, tuple[Any, str, bool]]:
    """Scalar options after applying the module model's defaults.

    The tuple is (JSON value, input kind, nullable). None-valued scalar fields are
    included so deployment-independent defaults can be set without first editing TOML.
    """
    try:
        merged = model.model_validate(dict(raw)).model_dump(mode="json")
    except Exception:
        merged = dict(raw)
    found: dict[str, tuple[Any, str, bool]] = {}
    model_fields = getattr(model, "model_fields", {})
    for path, value in _leaves(merged):
        if path.split(".", 1)[0] not in model_fields:
            continue
        if SECRET_KEY.search(path) or SERVER_OPTION.search(path):
            continue
        kind = _kind(value)
        nullable = False
        if "." not in path and path in model_fields:
            annotation_kind, nullable = _annotation_kind(model_fields[path].annotation)
            if kind is None:
                kind = annotation_kind
        if kind is not None:
            found[path] = (value, kind, nullable or value is None)
    return found


def processor_options_model(role: str, type_name: str) -> type[Any] | None:
    if role == "detector" and type_name == "llm":
        from georg.modules.processors.detect.llm import LlmDetectorOptions

        return LlmDetectorOptions
    if role in ("transcriber", "sermon_transcriber"):
        if type_name == "faster_whisper":
            from georg.modules.processors.transcribe.faster_whisper import FasterWhisperOptions

            return FasterWhisperOptions
        if type_name == "openai_compatible":
            from georg.modules.processors.transcribe.openai_compatible import TranscriberOptions

            return TranscriberOptions
    if role == "formatter":
        if type_name == "llama_cpp":
            from georg.modules.processors.format.llama_cpp import LlamaFormatterOptions

            return LlamaFormatterOptions
        if type_name == "openai_chat":
            from georg.modules.processors.format.openai_chat import FormatterOptions

            return FormatterOptions
    return None


def editable_settings(
    file_config: GeorgConfig, effective: GeorgConfig, overrides: Mapping[str, Any]
) -> list[EditableSetting]:
    """Every phase-1 editable setting, with the value the TOML file would have."""
    file_data = file_config.model_dump(mode="json")
    effective_data = effective.model_dump(mode="json")
    rows: list[EditableSetting] = []

    def add(
        key: str,
        label: str,
        kind: str,
        value: Any,
        file_value: Any,
        *,
        nullable: bool = False,
        choices: tuple[str, ...] = (),
        advanced: bool = True,
    ) -> None:
        rows.append(
            EditableSetting(
                key,
                label,
                kind,
                value,
                file_value,
                key in overrides,
                nullable=nullable,
                choices=choices,
                advanced=advanced,
            )
        )

    def direct(
        key: str, label: str, kind: str, *, nullable: bool = False, advanced: bool = True
    ) -> None:
        add(
            key,
            label,
            kind,
            value_at_data(effective_data, key),
            value_at_data(file_data, key),
            nullable=nullable,
            advanced=advanced,
        )

    direct("review.notify", "Review email recipients", "emails")
    direct("review.preachers", "Always-offered preacher names", "strings")
    direct("retention.days", "Retention days", "int")
    direct("idle_shutdown_minutes", "Idle power-off minutes", "int", nullable=True)
    direct("discovery.start_date", "Discovery start date", "date", nullable=True)
    direct("processors.sermon_transcribe_pad_ms", "Sermon transcription padding (ms)", "int")

    file_inputs_by_name = {i["name"]: i for i in file_data["inputs"]}
    for effective_input in effective_data["inputs"]:
        if effective_input["type"] != "google_drive":
            continue
        from georg.modules.inputs.google_drive import GoogleDriveInputOptions

        name = effective_input["name"]
        file_input = file_inputs_by_name.get(name)
        file_options = (
            _scalar_options(GoogleDriveInputOptions, file_input["options"]) if file_input else {}
        )
        effective_options = _scalar_options(GoogleDriveInputOptions, effective_input["options"])
        if "stable_minutes" in effective_options:
            value, kind, nullable = effective_options["stable_minutes"]
            file_value = file_options.get("stable_minutes", effective_options["stable_minutes"])[0]
            add(
                f"inputs.{name}.options.stable_minutes",
                f"Drive input {name}: stable minutes",
                kind,
                value,
                file_value,
                nullable=nullable,
            )

    for role in ("detector", "transcriber", "sermon_transcriber", "formatter"):
        file_module = file_data["processors"].get(role)
        effective_module = effective_data["processors"].get(role)
        if not isinstance(file_module, dict) or not isinstance(effective_module, dict):
            continue
        model = processor_options_model(role, str(file_module["type"]))
        if model is None:
            continue
        file_options = _scalar_options(model, file_module["options"])
        effective_options = _scalar_options(model, effective_module["options"])
        for option, (value, kind, nullable) in sorted(effective_options.items()):
            file_value = file_options.get(option, effective_options[option])[0]
            add(
                f"processors.{role}.options.{option}",
                f"{role.replace('_', ' ').title()} option: {option}",
                kind,
                value,
                file_value,
                nullable=nullable,
            )

    file_outputs_by_name = {o["name"]: o for o in file_data["outputs"]}
    for effective_output in effective_data["outputs"]:
        if effective_output["type"] != "wordpress":
            continue
        from georg.modules.outputs.wordpress import WordPressOptions

        name = effective_output["name"]
        file_output = file_outputs_by_name.get(name)
        add(
            f"outputs.{name}.transcript",
            f"WordPress output {name}: include transcript",
            "bool",
            effective_output["transcript"],
            file_output["transcript"] if file_output else effective_output["transcript"],
        )
        file_options = (
            _scalar_options(WordPressOptions, file_output["options"]) if file_output else {}
        )
        effective_options = _scalar_options(WordPressOptions, effective_output["options"])
        for option, (value, kind, nullable) in sorted(effective_options.items()):
            file_value = file_options.get(option, effective_options[option])[0]
            add(
                f"outputs.{name}.options.{option}",
                f"WordPress output {name}: {option}",
                kind,
                value,
                file_value,
                nullable=nullable,
                choices=("draft", "private", "publish") if option == "status" else (),
                advanced=option not in ("status", "content_prefix", "filename"),
            )

    rendition_fields = ("channels", "sample_rate", "bitrate_kbps", "vbr_quality")
    file_renditions = {r["name"]: r for r in file_data["renditions"]}
    for rendition in effective_data["renditions"]:
        file_rendition = file_renditions[rendition["name"]]
        for field_name in rendition_fields:
            value = rendition[field_name]
            add(
                f"renditions.{rendition['name']}.{field_name}",
                f"Rendition {rendition['name']}: {field_name}",
                "int",
                value,
                file_rendition[field_name],
                nullable=field_name in ("bitrate_kbps", "vbr_quality"),
            )
    return rows
