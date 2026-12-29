# SPDX-License-Identifier: AGPL-3.0-only
"""Typed form generation, parsing, validation, and secret status for input/output modules."""

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import UnionType
from typing import Any, Final, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticUndefined

from georg.core.config import SECRET_PREFIX, NamedModuleConfig, OutputConfig, resolve_secret
from georg.core.errors import ConfigError
from georg.core.secrets import (
    DB_SECRET_PLACEHOLDER,
    MODULE_SECRET_FIELDS,
    SecretResolver,
    db_secret_ref,
)
from georg.web.env_secret_guard import ENV_REF_FORM_ERROR, HOST_SWAP_ERROR, is_env_ref_input

# Non-secret option fields identifying the host a module's secrets are sent to.
# Changing one of these while keeping a TOML-seeded env:NAME secret would send the
# server's environment variable to a different host, so the web UI requires a literal
# secret instead. Module types absent here talk to fixed hosts (Google APIs).
SECRET_HOST_FIELDS: Final[dict[str, tuple[str, ...]]] = {
    "wordpress": ("base_url",),
    "sftp": ("host", "port"),
    "static_archive": ("provider", "endpoint_url", "region"),
    "s3": ("endpoint_url", "region"),
}

MODULE_NAME_RE: Final = re.compile(r"^[a-z][a-z0-9_-]*$")

INPUT_TYPE_LABELS: Final[dict[str, str]] = {
    "google_drive": "Google Drive",
    "s3": "Amazon S3",
    "local_folder": "Local folder (server-only)",
}

OUTPUT_TYPE_LABELS: Final[dict[str, str]] = {
    "wordpress": "WordPress website",
    "sftp": "SFTP (e.g. phone line)",
    "google_drive_upload": "Google Drive archive",
    "static_archive": "Static sermon archive (S3-compatible)",
    "youtube": "YouTube channel (BYO)",
}

UI_CREATABLE_INPUT_TYPES: Final[tuple[str, ...]] = ("google_drive", "s3")
UI_CREATABLE_OUTPUT_TYPES: Final[tuple[str, ...]] = (
    "wordpress",
    "sftp",
    "google_drive_upload",
    "static_archive",
    "youtube",
)

# Server-populated runtime fields: never accepted from browser forms. The database
# stores logical `asset:<sha256>:<ext>` references (`logo_asset`); core resolves them
# into these path options when constructing the output (ADR 0006 §7).
HIDDEN_FIELDS: Final[dict[str, frozenset[str]]] = {
    "youtube": frozenset({"intro_path", "outro_path"}),
    "static_archive": frozenset(
        {
            "logo_path",
            "favicon_path",
            "apple_touch_icon_path",
            "body_woff2_path",
            "heading_woff2_path",
            "body_font_family",
            "heading_font_family",
            "body_font_size_px",
            "allow_insecure_base_url",
            "intro_path",
            "outro_path",
        }
    ),
}


@dataclass(frozen=True)
class AssetFieldSpec:
    """One validated public binary upload managed beside the typed options form."""

    name: str
    label: str
    accept: str
    help_text: str


ASSET_FIELDS: Final[dict[str, tuple[AssetFieldSpec, ...]]] = {
    "static_archive": (
        AssetFieldSpec(
            "logo",
            "Logo image",
            ".png,image/png,.webp,image/webp",
            "PNG or WebP, at most 256 KiB. Public: it is published to the archive. "
            "SVG is not supported.",
        ),
        AssetFieldSpec(
            "favicon",
            "Favicon (optional)",
            ".png,image/png,.ico,image/x-icon",
            "PNG or ICO, at most 64 KiB. When cleared, the logo is used instead.",
        ),
        AssetFieldSpec(
            "intro",
            "Intro video (optional)",
            ".mp4,video/mp4,.mov,video/quicktime",
            "MP4 or QuickTime, at most 200 MiB. Prepended to every archive sermon video.",
        ),
        AssetFieldSpec(
            "outro",
            "Outro video (optional)",
            ".mp4,video/mp4,.mov,video/quicktime",
            "MP4 or QuickTime, at most 200 MiB. Appended to every archive sermon video.",
        ),
    ),
    "youtube": (
        AssetFieldSpec(
            "intro",
            "Intro video (optional)",
            ".mp4,video/mp4,.mov,video/quicktime",
            "MP4 or QuickTime, at most 200 MiB. Prepended to every published video.",
        ),
        AssetFieldSpec(
            "outro",
            "Outro video (optional)",
            ".mp4,video/mp4,.mov,video/quicktime",
            "MP4 or QuickTime, at most 200 MiB. Appended to every published video.",
        ),
    ),
}

READ_ONLY_FIELDS: Final[dict[str, frozenset[str]]] = {
    "local_folder": frozenset({"root", "glob"}),
    "google_drive": frozenset({"credentials_file"}),
    "google_drive_upload": frozenset({"credentials_file"}),
    "sftp": frozenset({"key_path", "known_hosts"}),
}

TEXTAREA_SECRET_FIELDS: Final[frozenset[str]] = frozenset({"credentials_json", "private_key"})


def options_model_for(module_type: str) -> type[BaseModel] | None:
    """Return the Pydantic options model for an input or output module type."""
    if module_type == "google_drive":
        from georg.modules.inputs.google_drive import GoogleDriveInputOptions

        return GoogleDriveInputOptions
    if module_type == "local_folder":
        from georg.modules.inputs.local_folder import LocalFolderOptions

        return LocalFolderOptions
    if module_type == "s3":
        from georg.modules.inputs.s3 import S3InputOptions

        return S3InputOptions
    if module_type == "wordpress":
        from georg.modules.outputs.wordpress import WordPressOptions

        return WordPressOptions
    if module_type == "sftp":
        from georg.modules.outputs.sftp import SftpOptions

        return SftpOptions
    if module_type == "google_drive_upload":
        from georg.modules.outputs.google_drive_upload import GoogleDriveUploadOptions

        return GoogleDriveUploadOptions
    if module_type == "static_archive":
        from georg.modules.outputs.static_archive.options import StaticArchiveOptions

        return StaticArchiveOptions
    if module_type == "youtube":
        from georg.modules.outputs.youtube import YouTubeOptions

        return YouTubeOptions
    return None


@dataclass(frozen=True)
class FieldSpec:
    """One rendered form field generated from a module's Pydantic options model."""

    name: str
    label: str
    kind: Literal[
        "text",
        "password",
        "secret_textarea",
        "bool",
        "int",
        "float",
        "choice",
        "strings",
        "json",
    ]
    required: bool
    nullable: bool
    default: Any
    choices: tuple[str, ...] = ()
    choice_labels: tuple[str, ...] = ()
    is_secret: bool = False
    read_only: bool = False
    help_text: str = ""


def _field_kind(
    name: str, annotation: Any, *, is_secret: bool
) -> tuple[
    Literal[
        "text",
        "password",
        "secret_textarea",
        "bool",
        "int",
        "float",
        "choice",
        "strings",
        "json",
    ],
    bool,
    tuple[str, ...],
]:
    nullable = False
    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        args = [a for a in get_args(annotation) if a is not type(None)]
        nullable = len(args) != len(get_args(annotation))
        if len(args) == 1:
            annotation = args[0]
            origin = get_origin(annotation)
    if is_secret:
        return (
            ("secret_textarea" if name in TEXTAREA_SECRET_FIELDS else "password"),
            nullable,
            (),
        )
    if origin is Literal:
        choices = tuple(str(a) for a in get_args(annotation))
        return "choice", nullable, choices
    if origin in (dict, Mapping):
        return "json", nullable, ()
    if origin in (tuple, list, Sequence):
        return "strings", nullable, ()
    if annotation is bool:
        return "bool", nullable, ()
    if annotation is int:
        return "int", nullable, ()
    if annotation is float:
        return "float", nullable, ()
    if annotation in (str, Path):
        return "text", nullable, ()
    return "text", nullable, ()


def fields_for(module_type: str) -> list[FieldSpec]:
    """Generate ordered form field specs from the module's Pydantic options model."""
    model = options_model_for(module_type)
    if model is None:
        return []
    secret_fields = set(MODULE_SECRET_FIELDS.get(module_type, ()))
    read_only_fields = READ_ONLY_FIELDS.get(module_type, frozenset())
    hidden_fields = HIDDEN_FIELDS.get(module_type, frozenset())
    specs: list[FieldSpec] = []
    for name, info in model.model_fields.items():
        if name in hidden_fields:
            continue
        is_secret = name in secret_fields
        kind, nullable, choices = _field_kind(name, info.annotation, is_secret=is_secret)
        if info.is_required():
            default: Any = None
        elif info.default is not PydanticUndefined:
            default = info.default
        elif info.default_factory is not None:
            default = info.default_factory()  # type: ignore[call-arg]
        else:
            default = None
        choice_labels = choices
        if module_type == "static_archive" and name == "provider":
            choice_labels = tuple(
                {
                    "aws": "AWS S3",
                    "r2": "Cloudflare R2",
                    "backblaze": "Backblaze B2",
                    "minio": "MinIO",
                    "custom": "Custom S3-compatible",
                }.get(choice, choice)
                for choice in choices
            )
        specs.append(
            FieldSpec(
                name=name,
                label=name.replace("_", " ").capitalize(),
                kind=kind,
                required=info.is_required(),
                nullable=nullable,
                default=default,
                choices=choices,
                choice_labels=choice_labels,
                is_secret=is_secret,
                read_only=name in read_only_fields,
                help_text=(info.description or "").strip(),
            )
        )
    return specs


def secret_status(
    raw_value: Any,
    *,
    has_ciphertext: bool,
    box_configured: bool,
) -> str:
    """Human-readable status of a write-only secret field (never reveals plaintext)."""
    if raw_value == DB_SECRET_PLACEHOLDER:
        if not has_ciphertext:
            return "Missing (re-enter after export)"
        if not box_configured:
            return "Saved in Georg (GEORG_SECRETS_KEY not set)"
        return "Saved in Georg"
    if isinstance(raw_value, str) and raw_value.startswith(SECRET_PREFIX):
        env_name = raw_value.removeprefix(SECRET_PREFIX)
        state = "set" if os.environ.get(env_name) else "missing"
        return f"{raw_value} ({state})"
    if raw_value in (None, ""):
        return "Not set"
    return "Set"


def format_field_value(spec: FieldSpec, options: Mapping[str, Any]) -> Any:
    """Format a non-secret field's current value for rendering in an HTML form."""
    if spec.is_secret:
        return ""
    value = options.get(spec.name, spec.default)
    if spec.kind == "json":
        if isinstance(value, str):
            return value
        return json.dumps(value if value is not None else {}, indent=2)
    if spec.kind == "strings":
        if isinstance(value, list | tuple):
            return "\n".join(str(v) for v in value)
        return "" if value is None else str(value)
    if value is None:
        return ""
    return value


# Branding is rediscovered automatically from `church_url` on every archive rebuild
# and the admin form no longer prompts for it (ADR 0006 §7). The options model still
# requires the fields, so a freshly created output seeds neutral placeholders that
# the first rebuild's discovery overwrites; stored values then serve as the
# last-known fallback whenever the main website is unreachable.
STATIC_ARCHIVE_BRAND_PLACEHOLDERS: Final = {
    "church_name": "Church",
    "archive_title": "Sermons",
    "accent": "#354f8c",
    "background": "#ffffff",
}


def parse_form_options(
    module_type: str,
    form: Mapping[str, Any],
    *,
    existing_options: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str], list[str], str | None, dict[str, str]]:
    """Parse and validate form fields for `module_type`.

    Returns `(options, new_secrets, clear_secrets, error_message, field_errors)`.
    """
    model = options_model_for(module_type)
    if model is None:
        return {}, {}, [], f"Unknown module type {module_type!r}.", {}

    existing = dict(existing_options or {})
    if module_type == "static_archive":
        form = {
            **{
                f"opt_{key}": default
                for key, default in STATIC_ARCHIVE_BRAND_PLACEHOLDERS.items()
                if f"opt_{key}" not in form and key not in existing
            },
            **form,
        }
    options: dict[str, Any] = {}
    new_secrets: dict[str, str] = {}
    clear_secrets: list[str] = []
    field_errors: dict[str, str] = {}

    def fail(
        message: str, field: str | None = None
    ) -> tuple[dict[str, Any], dict[str, str], list[str], str, dict[str, str]]:
        if field:
            field_errors[field] = message
        return options, new_secrets, clear_secrets, message, dict(field_errors)

    for spec in fields_for(module_type):
        if spec.read_only:
            if spec.name in existing:
                options[spec.name] = existing[spec.name]
            continue

        field_key = f"opt_{spec.name}"
        present = field_key in form
        raw = str(form.get(field_key, "")).strip()

        # Inputs in provider-hidden rows are disabled and never submitted: that is a
        # UI accommodation, not an intent to clear, so an existing value carries
        # forward exactly like a read-only field's. The exception is a provider
        # switch: storage connection settings from the old provider must not shadow
        # the new one (a custom endpoint would otherwise make AWS setup impossible).
        if not present and spec.name in existing:
            provider_connection_fields = {
                "endpoint_url",
                "region",
                "addressing_style",
                "cloudfront_distribution_id",
            }
            provider_changed = (
                spec.name in provider_connection_fields
                and str(form.get("opt_provider", "")).strip()
                != str(existing.get("provider", "")).strip()
            )
            if provider_changed:
                options[spec.name] = None
            else:
                options[spec.name] = existing[spec.name]
            continue

        if raw.startswith("dbsecret:"):
            field_errors[spec.name] = f"{spec.label} cannot contain a database secret reference."
            continue

        if spec.is_secret:
            clear_flag = bool(form.get(f"clear_{spec.name}"))
            if clear_flag:
                clear_secrets.append(spec.name)
                if spec.nullable:
                    options[spec.name] = None
                continue
            if not raw:
                if spec.name in existing:
                    options[spec.name] = existing[spec.name]
                elif not spec.required:
                    options[spec.name] = spec.default
                continue
            if is_env_ref_input(raw):
                field_errors[spec.name] = ENV_REF_FORM_ERROR
                continue
            new_secrets[spec.name] = raw
            options[spec.name] = DB_SECRET_PLACEHOLDER
            continue

        if spec.kind == "bool":
            options[spec.name] = raw.lower() in ("true", "1", "yes", "on")
        elif spec.kind == "json":
            if not raw:
                options[spec.name] = {} if not spec.nullable else None
            else:
                try:
                    parsed_json = json.loads(raw)
                except json.JSONDecodeError as exc:
                    field_errors[spec.name] = f"{spec.label} must be valid JSON ({exc.msg})."
                    options[spec.name] = raw
                    continue
                if not isinstance(parsed_json, dict):
                    field_errors[spec.name] = f"{spec.label} must be a JSON object."
                    options[spec.name] = raw
                    continue
                options[spec.name] = parsed_json
        elif spec.kind == "strings":
            items = [line.strip() for line in re.split(r"[\n,]", raw) if line.strip()]
            options[spec.name] = items
        elif not raw:
            if spec.nullable:
                options[spec.name] = None
            elif present and spec.kind == "text" and isinstance(spec.default, str):
                options[spec.name] = ""
            elif not spec.required:
                options[spec.name] = spec.default
            else:
                options[spec.name] = ""
        elif spec.kind == "int":
            try:
                options[spec.name] = int(raw)
            except ValueError:
                field_errors[spec.name] = f"{spec.label} must be a whole number."
                options[spec.name] = raw
        elif spec.kind == "float":
            try:
                options[spec.name] = float(raw)
            except ValueError:
                field_errors[spec.name] = f"{spec.label} must be a number."
                options[spec.name] = raw
        else:
            options[spec.name] = raw

    # Server-only hidden fields never come from the browser, but an existing stored
    # value (e.g. a TOML-imported path) is carried forward rather than silently dropped.
    for field in HIDDEN_FIELDS.get(module_type, frozenset()):
        if field in existing and field not in options:
            options[field] = existing[field]

    # A field that failed to parse keeps its raw text for re-display, so the model
    # validation below cannot run; every other field was still parsed, which keeps
    # untouched settings intact when the form is re-rendered and resubmitted.
    if field_errors:
        first_field, first_message = next(iter(field_errors.items()))
        return (
            options,
            new_secrets,
            clear_secrets,
            f"{first_field}: {first_message}",
            dict(field_errors),
        )

    # Validate with the module's Pydantic options model (dummy non-empty value for placeholders).
    to_validate = dict(options)
    for field in MODULE_SECRET_FIELDS.get(module_type, ()):
        if to_validate.get(field) == DB_SECRET_PLACEHOLDER:
            to_validate[field] = new_secrets.get(field, "placeholder")
    try:
        validated = model.model_validate(to_validate).model_dump(mode="json")
    except ValidationError as exc:
        # Map every validation error onto its field so the form can highlight each
        # offending input; cross-field model errors (empty loc) attach by field names
        # mentioned in the message, and whatever cannot be attributed stays in the
        # top alert only.
        for error in exc.errors():
            loc = ".".join(str(p) for p in error.get("loc", ()))
            msg = error.get("msg", str(exc))
            field = loc.split(".", 1)[0] if loc else ""
            if not field:
                names = sorted(
                    (spec.name for spec in fields_for(module_type)),
                    key=len,
                    reverse=True,
                )
                field = next(
                    (name for name in names if re.search(rf"\b{re.escape(name)}\b", msg)),
                    "",
                )
            if field and field not in field_errors:
                field_errors[field] = msg
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ()))
        msg = first.get("msg", str(exc))
        return fail(f"{loc}: {msg}" if loc else msg, None)

    # Restore placeholders and omit plaintext secrets from options_json.
    for field in MODULE_SECRET_FIELDS.get(module_type, ()):
        if options.get(field) == DB_SECRET_PLACEHOLDER:
            validated[field] = DB_SECRET_PLACEHOLDER
        elif field in clear_secrets and field not in options:
            validated.pop(field, None)

    # Host-swap guard: a TOML-seeded env:NAME secret preserved via a blank input may
    # never be sent to a different host or endpoint than the current version targets.
    host_fields = SECRET_HOST_FIELDS.get(module_type, ())
    if host_fields and existing:

        def normalized(opts: Mapping[str, Any]) -> Mapping[str, Any]:
            # TOML-imported options may omit defaulted fields, and validators derive
            # some host fields from others (region = "auto" for R2): compare only after
            # running both sides through the same validation so an untouched host
            # field is not misread as changed. Secret placeholders are substituted so
            # key-format validators pass.
            dummy = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
            cleaned = {
                k: (dummy if isinstance(v, str) and v.startswith(("env:", "dbsecret:")) else v)
                for k, v in opts.items()
            }
            if module_type == "sftp" and cleaned.get("private_key") == dummy:
                cleaned["private_key"] = None
                if not cleaned.get("password") and not cleaned.get("key_path"):
                    cleaned["password"] = dummy
            try:
                return model.model_validate(cleaned).model_dump(mode="json")
            except Exception:
                return opts

        existing_normalized = normalized(existing)
        host_changed = any(validated.get(f) != existing_normalized.get(f) for f in host_fields)
        if host_changed:
            for field in MODULE_SECRET_FIELDS.get(module_type, ()):
                kept = validated.get(field)
                if (
                    isinstance(kept, str)
                    and kept.startswith(SECRET_PREFIX)
                    and field not in new_secrets
                ):
                    return fail(HOST_SWAP_ERROR, field)
    return validated, new_secrets, clear_secrets, None, field_errors


def build_candidate_for_test(
    kind: Literal["input", "output"],
    name: str,
    module_type: str,
    options: Mapping[str, Any],
    new_secrets: Mapping[str, str],
    *,
    renditions: Sequence[str] = (),
    transcript: bool = False,
    existing_version_id: int | None = None,
    base_resolver: SecretResolver | None = None,
) -> tuple[NamedModuleConfig | OutputConfig, SecretResolver]:
    """Build an unsaved module config + candidate secret resolver for pre-save connection tests."""
    materialized = dict(options)
    for field, val in list(materialized.items()):
        if val == DB_SECRET_PLACEHOLDER:
            vid = existing_version_id or 0
            materialized[field] = db_secret_ref(vid, field)

    def candidate_resolver(value: str) -> str:
        if value.startswith("dbsecret:"):
            vid_str, _, field = value.removeprefix("dbsecret:").partition(":")
            if field in new_secrets:
                return new_secrets[field]
            if (
                existing_version_id is not None
                and vid_str == str(existing_version_id)
                and base_resolver is not None
            ):
                return base_resolver(value)
            raise ValueError("cannot resolve secret from another module version")
        if base_resolver is not None:
            return base_resolver(value)
        return resolve_secret(value)

    if kind == "input":
        return NamedModuleConfig(
            name=name, type=module_type, options=materialized
        ), candidate_resolver
    return (
        OutputConfig(
            name=name,
            type=module_type,
            options=materialized,
            renditions=tuple(renditions),
            transcript=transcript,
        ),
        candidate_resolver,
    )


def apply_asset_uploads(
    module_type: str,
    *,
    form: Mapping[str, Any],
    files: Mapping[str, bytes],
    options: dict[str, Any],
    existing_options: Mapping[str, Any],
    data_dir: Path,
) -> str | None:
    """Validate, store, replace, or clear branding asset uploads; mutates `options`.

    `files` maps asset field names to their uploaded bytes (empty/absent when no new
    file was chosen). Returns a form error message or None. Stored options carry only
    logical `asset:<sha256>:<ext>` references, never paths or bytes.
    """
    from georg.core.assets import (
        AssetError,
        store_asset,
        validate_favicon,
        validate_logo,
        validate_video,
    )

    validators = {
        "logo": validate_logo,
        "favicon": validate_favicon,
        "intro": validate_video,
        "outro": validate_video,
    }
    for spec in ASSET_FIELDS.get(module_type, ()):
        key = f"{spec.name}_asset"
        if form.get(f"clear_asset_{spec.name}"):
            options.pop(key, None)
            # A carried-forward server-side path (TOML import) would otherwise
            # resurrect the image the admin just cleared.
            options.pop(f"{spec.name}_path", None)
            continue
        data = files.get(spec.name)
        if data:
            try:
                ext = validators[spec.name](data)
            except AssetError as exc:
                return f"{spec.label}: {exc}"
            except ConfigError as exc:
                return f"{spec.label}: {exc}"
            options[key] = store_asset(data_dir, data, ext)
            continue
        if key in existing_options:
            options[key] = existing_options[key]
    # Discovery-managed assets (apple touch icons and self-hosted fonts) are not
    # manual upload fields, but an unrelated admin edit must not silently drop
    # their last-known persisted references.
    discovery_managed_assets = {
        "apple_touch_icon_asset",
        "body_woff2_asset",
        "heading_woff2_asset",
    }
    for key, value in existing_options.items():
        if key in discovery_managed_assets and key not in options:
            options[key] = value
    return None
