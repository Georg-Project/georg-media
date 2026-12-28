# SPDX-License-Identifier: AGPL-3.0-only
"""Configuration schema, loaded from a TOML file.

Secrets never appear in the file. An option value of the form "env:NAME" is a
reference to the environment variable NAME, resolved by `resolve_secret` when a
module is constructed.
"""

import os
import tomllib
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from georg.core.errors import ConfigError

SECRET_PREFIX = "env:"
GEORG_PLATFORM_OIDC_ISSUER: Final = "https://id.georg.church"
MP3_SAMPLE_RATES: Final = frozenset({8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000})


class _Section(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ModuleConfig(_Section):
    type: str
    """Registered module type, e.g. "google_drive" or "lemonfox"."""
    options: dict[str, Any] = Field(default_factory=dict)


class NamedModuleConfig(ModuleConfig):
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]*$")
    version_id: int | None = None
    """Database `module_config_versions.id` when assembled from the database; None for TOML."""


class OutputConfig(NamedModuleConfig):
    renditions: tuple[str, ...] = ()
    transcript: bool = False


def video_rendition_names(outputs: Iterable[OutputConfig]) -> set[str]:
    """Rendition names produced by the configured video outputs."""
    names: set[str] = set()
    for output in outputs:
        if output.type != "youtube" and "video_mode" not in output.options:
            continue
        rendition = output.options.get("video_rendition", "sermon_video")
        if isinstance(rendition, str) and rendition:
            names.add(rendition)
    return names


class RenditionSpec(_Section):
    """An MP3 rendition cut from the mastered service audio."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_-]*$")
    span: Literal["service", "sermon"]
    channels: Literal[1, 2] = 1
    sample_rate: int = 44100
    """Output sample rate; 0 lets FFmpeg choose a rate the MP3 encoder supports."""
    bitrate_kbps: int | None = None
    """Constant bitrate; mutually exclusive with `vbr_quality`."""
    vbr_quality: int | None = Field(default=None, ge=0, le=9)

    @field_validator("sample_rate")
    @classmethod
    def _mp3_sample_rate(cls, value: int) -> int:
        if value != 0 and value not in MP3_SAMPLE_RATES:
            rates = ", ".join(str(rate) for rate in sorted(MP3_SAMPLE_RATES))
            raise ValueError(f"sample_rate must be 0 (automatic) or one of {rates}")
        return value

    @model_validator(mode="after")
    def _one_rate_mode(self) -> "RenditionSpec":
        if (self.bitrate_kbps is None) == (self.vbr_quality is None):
            raise ValueError("set exactly one of bitrate_kbps or vbr_quality")
        return self


def default_renditions() -> tuple[RenditionSpec, ...]:
    """The renditions the St. Paul church machine has been producing."""
    return (
        RenditionSpec(name="sermon", span="sermon", channels=1, vbr_quality=2),
        RenditionSpec(name="service_hq", span="service", channels=2, vbr_quality=2),
        RenditionSpec(
            name="service_phone", span="service", channels=1, sample_rate=22050, bitrate_kbps=48
        ),
        RenditionSpec(
            name="sermon_phone", span="sermon", channels=1, sample_rate=22050, bitrate_kbps=48
        ),
    )


class ProcessorsConfig(_Section):
    classifier: ModuleConfig
    detector: ModuleConfig = ModuleConfig(type="llm")
    """Defaults to the local transcript-outline detector, which needs no API key."""
    transcriber: ModuleConfig
    sermon_transcriber: ModuleConfig | None = None
    """Optional transcriber used again on the extracted sermon audio."""
    sermon_transcribe_pad_ms: int = Field(default=2_000, ge=0)
    """Audio padding on each side of the sermon for the sermon-only transcription."""
    formatter: ModuleConfig = ModuleConfig(type="llama_cpp")
    """Defaults to the local llama.cpp formatter, which needs no API key."""
    metadata: ModuleConfig


class SmtpConfig(_Section):
    host: str
    port: int = 587
    starttls: bool = True
    username: str | None = None
    """May be an "env:NAME" reference."""
    password: str | None = None
    """Normally an "env:NAME" reference."""
    sender: str
    """From address, e.g. "Georg <georg@example.org>"."""


HideableField = Literal["preacher", "series", "summary", "occasion", "scripture", "service_time"]

RESERVED_RENDITIONS: Final = ("preview", "sermon_preview", "service_preview")
"""Names of the built-in review previews."""


class ReviewConfig(_Section):
    require_approval: bool = True
    notify: tuple[str, ...] = ()
    """Email addresses told when a service is ready for review or a job fails for good."""
    base_url: str | None = None
    """Public address of the review web app, used for links in notices."""
    smtp: SmtpConfig | None = None
    hidden_fields: tuple[HideableField, ...] = ()
    """Optional metadata fields left off the review form; saving keeps their values."""
    preachers: tuple[str, ...] = ()
    """Full names always offered as Preacher suggestions, after names from past sermons."""
    preacher_recent_days: int = Field(default=90, ge=0)
    """Preachers of sermons within this many days of the reviewed service come first."""


class CalendarConfig(_Section):
    book: Literal["lsb"] = "lsb"
    """Bundled day-name list (georg/data/calendars/<book>.toml)."""
    lectionary: Literal["three-year", "one-year"] = "three-year"
    occasions: Path | None = None
    """Local TOML in the same format, merged over the bundled names."""


class DiscoveryConfig(_Section):
    start_date: date | None = None
    """Oldest service date automatic discovery picks up; unset means no cutoff.
    `georg discover --since` overrides it for one run."""


class RetentionConfig(_Section):
    days: int = Field(default=60, ge=0)
    """Delete a service's stored files this many days after its sermon was last published
    through Georg (or after discovery, if never published); 0 turns cleanup off."""


class WordPressAuthConfig(_Section):
    """Optional browser sign-in through a georg-bridge WordPress site."""

    enabled: bool = False
    site_url: str
    key_id: str = Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")
    key: str
    allow_insecure_http: bool = False
    version_id: int | None = None
    """Database `wordpress_auth_versions.id` when assembled from the database; None for TOML."""

    @model_validator(mode="after")
    def _https(self) -> "WordPressAuthConfig":
        scheme = self.site_url.split(":", 1)[0].lower()
        if scheme != "https" and not (scheme == "http" and self.allow_insecure_http):
            raise ValueError("site_url must be https:// (allow_insecure_http is for local tests)")
        return self


class OidcAuthConfig(_Section):
    """Optional browser sign-in through an OIDC identity provider (ADR 0008)."""

    enabled: bool = False
    provider: Literal["georg", "custom"] | None = None
    issuer_url: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    """May be an "env:NAME" reference; None for a public PKCE client."""
    org_id: str | None = None
    version_id: int | None = None
    """Database `oidc_auth_versions.id` when assembled from the database; None for TOML."""

    @model_validator(mode="after")
    def _https(self) -> "OidcAuthConfig":
        if self.issuer_url is not None:
            scheme = self.issuer_url.split(":", 1)[0].lower()
            if scheme != "https":
                raise ValueError("issuer_url must be https://")
        if self.enabled and self.provider == "georg" and not self.org_id:
            raise ValueError("Georg Platform OIDC sign-in requires org_id")
        return self


class GeorgConfig(_Section):
    instance: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    """Short stable name; part of every publication key, so never change it."""
    data_dir: Path
    timezone: str = "UTC"
    language: str = "en"
    inputs: tuple[NamedModuleConfig, ...] = ()
    processors: ProcessorsConfig
    renditions: tuple[RenditionSpec, ...] = Field(default_factory=default_renditions)
    outputs: tuple[OutputConfig, ...] = ()
    review: ReviewConfig = ReviewConfig()
    wordpress_auth: WordPressAuthConfig | None = None
    oidc_auth: OidcAuthConfig | None = None
    discovery: DiscoveryConfig = DiscoveryConfig()
    retention: RetentionConfig = RetentionConfig()
    calendar: CalendarConfig = CalendarConfig()
    idle_shutdown_minutes: int | None = Field(default=None, gt=0)
    """Power the host off after this long with no jobs and no web requests (off if unset)."""
    idle_shutdown_command: tuple[str, ...] = Field(
        default=("sudo", "systemctl", "poweroff"), min_length=1
    )
    """Run by the worker's idle watchdog; see docs/deploy-aws.md for the container setup."""

    @model_validator(mode="after")
    def _references(self) -> "GeorgConfig":
        for group in (self.inputs, self.outputs, self.renditions):
            names = [item.name for item in group]
            if len(names) != len(set(names)):
                raise ValueError(f"duplicate names: {names}")
        known = {r.name for r in self.renditions} | video_rendition_names(self.outputs)
        reserved = {r.name for r in self.renditions}.intersection(RESERVED_RENDITIONS)
        if reserved:
            raise ValueError(
                f"rendition names {sorted(reserved)} are reserved for built-in previews"
            )
        for out in self.outputs:
            missing = set(out.renditions) - known
            if missing:
                raise ValueError(f"output {out.name!r} uses unknown renditions {sorted(missing)}")
        return self


def load_config(path: Path) -> GeorgConfig:
    try:
        with path.open("rb") as f:
            raw = tomllib.load(f)
        return GeorgConfig.model_validate(raw)
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def resolve_secret(value: str) -> str:
    """Return the value, or the referenced environment variable for "env:NAME"."""
    if not value.startswith(SECRET_PREFIX):
        return value
    name = value.removeprefix(SECRET_PREFIX)
    try:
        return os.environ[name]
    except KeyError:
        raise ConfigError(f"environment variable {name} is not set") from None
