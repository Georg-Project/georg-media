# SPDX-License-Identifier: AGPL-3.0-only
"""Typed configuration for the `static_archive` output (ADR 0006)."""

import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from georg.core.errors import ConfigError

FONT_PRESETS = frozenset({"system_serif", "system_sans", "classic_pairing"})
HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
FONT_NAME = re.compile(r"^[A-Za-z0-9 \-]{1,60}$")


def check_hex_color(value: str, field: str) -> str:
    if not HEX_COLOR.match(value):
        raise ValueError(f"{field} must be a #RRGGBB hex color")
    return value.lower()


def _luminance_channel(channel: float) -> float:
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def relative_luminance(hex_color: str) -> float:
    """WCAG relative luminance of a #RRGGBB color."""
    r = int(hex_color[1:3], 16) / 255
    g = int(hex_color[3:5], 16) / 255
    b = int(hex_color[5:7], 16) / 255
    return (
        0.2126 * _luminance_channel(r)
        + 0.7152 * _luminance_channel(g)
        + 0.0722 * _luminance_channel(b)
    )


def contrast_ratio(foreground: str, background: str) -> float:
    """WCAG contrast ratio between two #RRGGBB colors, in [1, 21]."""
    lighter = max(relative_luminance(foreground), relative_luminance(background))
    darker = min(relative_luminance(foreground), relative_luminance(background))
    return (lighter + 0.05) / (darker + 0.05)


class StaticArchiveOptions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: Literal["aws", "r2", "backblaze", "minio", "custom"] = Field(
        default="custom",
        description=(
            "Storage provider preset. Choose Cloudflare R2, Backblaze B2, MinIO, or AWS S3 "
            "for guided validation; choose Custom for another S3-compatible service."
        ),
    )
    bucket: str = Field(min_length=1)
    region: str | None = Field(
        default=None,
        description=(
            "Storage region. Use auto for Cloudflare R2; AWS uses regions such as us-east-1."
        ),
    )
    prefix: str = ""
    """Optional key prefix, normalized without a leading slash, ending in '/' when set."""
    base_url: str
    """Canonical public site root, e.g. "https://sermons.example.org"."""
    timezone: str | None = None
    cloudfront_distribution_id: str | None = Field(
        default=None,
        description="Optional AWS CloudFront distribution id. Leave empty for R2, B2, and MinIO.",
    )
    endpoint_url: str | None = Field(
        default=None,
        description=(
            "S3 API endpoint. For Cloudflare R2 use "
            "https://<account_id>.r2.cloudflarestorage.com; leave empty for AWS S3."
        ),
    )
    addressing_style: Literal["virtual", "path"] | None = Field(
        default=None,
        description="Usually automatic. MinIO commonly uses path addressing.",
    )
    auth_mode: Literal["instance_role", "access_key"] = "instance_role"
    access_key_id: str | None = None
    secret_access_key: str | None = None
    rendition: str = "sermon"
    include_sermon_video: bool = Field(
        default=False,
        description=(
            "Publish permanent 720p30 sermon video beside the audio when the recording "
            "has a video stream. Disabled archives do no video rendering or publishing."
        ),
    )
    video_mode: Literal["sermon_only", "sermon_and_readings"] = Field(
        default="sermon_only",
        description=(
            "Video cut mode. sermon_and_readings includes Scripture reading spans marked "
            "on the review page; full_service is intentionally unavailable."
        ),
    )
    video_rendition: str = Field(
        default="archive_video",
        pattern=r"^[a-z][a-z0-9_-]*$",
        description=(
            "Internal rendition name for archive video. The archive_video default does not "
            "collide with YouTube's sermon_video default, so both outputs can run together."
        ),
    )
    video_bitrate_kbps: int = Field(
        default=1000,
        ge=300,
        le=6000,
        description="Permanent archive video bitrate in kbps (DEC-005 v4 default: about 1.0 Mbps).",
    )
    video_width: int = Field(default=1280, ge=320, le=1920)
    video_height: int = Field(default=720, ge=240, le=1080)
    intro_asset: str | None = Field(
        default=None,
        description="Optional managed intro video asset prepended to published archive video.",
    )
    outro_asset: str | None = Field(
        default=None,
        description="Optional managed outro video asset appended to published archive video.",
    )
    intro_path: str | None = None
    """Resolved local path of the managed intro video asset."""
    outro_path: str | None = None
    """Resolved local path of the managed outro video asset."""
    draw_overlay_badges: bool = Field(
        default=True,
        description="Draw Scripture labels over reading segments in sermon_and_readings video.",
    )
    transition_fade_ms: int = Field(
        default=1000,
        ge=0,
        le=3000,
        description="Fade duration between video segments in milliseconds.",
    )
    phone_sermon_rendition: str | None = Field(
        default=None,
        pattern=r"^[a-z][a-z0-9_-]*$",
        description=(
            "Optional sermon rendition published for Dial-a-Sermon, for example "
            "sermon_phone. Leave empty to disable sermon phone audio."
        ),
    )
    phone_service_rendition: str | None = Field(
        default=None,
        pattern=r"^[a-z][a-z0-9_-]*$",
        description=(
            "Optional full-service rendition published for Dial-a-Sermon, for example "
            "service_phone. Leave empty to disable service phone audio."
        ),
    )
    phone_stream_pcm: bool = Field(
        default=False,
        description=(
            "Also publish immutable 16 kHz raw PCM renditions for the optional ECS "
            "Dial-a-Sermon streamer. Disabled archives use only zero-extra-storage MP3 chunks."
        ),
    )
    phone_limit: int = Field(
        default=0,
        ge=0,
        description=(
            "Maximum number of newest items in phone/manifest.json; 0 includes all available items."
        ),
    )
    phone_greeting_url: str | None = Field(
        default=None,
        description="Optional HTTPS URL of a custom Dial-a-Sermon greeting MP3.",
    )
    include_bulletin_pdf: bool = Field(
        default=False,
        description=(
            "Publish a bulletin PDF alongside each sermon when the publication carries "
            "a bulletin_pdf artifact. Disabled archives never upload or link bulletins."
        ),
    )
    church_name: str = Field(min_length=1)
    archive_title: str = Field(min_length=1)
    church_url: str | None = None
    logo_path: str | None = None
    """Resolved local path of the validated logo asset (PNG or WebP)."""
    favicon_path: str | None = None
    """Resolved local path of the validated favicon asset (PNG or ICO)."""
    apple_touch_icon_path: str | None = None
    """Resolved local path of the validated apple touch icon asset (PNG or ICO)."""
    body_woff2_path: str | None = None
    """Resolved local path of the validated self-hosted body WOFF2 font."""
    heading_woff2_path: str | None = None
    """Resolved local path of the validated self-hosted heading WOFF2 font."""
    body_font_family: str | None = None
    """Discovered main-site body font family, sanitized to a plain font name."""
    heading_font_family: str | None = None
    """Discovered main-site heading font family, sanitized to a plain font name."""
    body_font_size_px: int | None = Field(default=None, ge=14, le=22)
    """Discovered main-site body text size in pixels, clamped to readable bounds."""
    accent: str
    background: str = "#ffffff"
    surface: str = "#f6f3ed"
    text: str = "#1e242c"
    muted_text: str = "#5a6370"
    font_preset: Literal["system_serif", "system_sans", "classic_pairing"] = "system_serif"
    feed_title: str | None = None
    feed_description: str | None = None
    feed_language: str = "en"
    feed_author: str | None = None
    feed_artwork_url: str | None = None
    feed_category: str = "Religion & Spirituality"
    feed_subcategory: str | None = None
    feed_keywords: str | None = None
    feed_explicit: bool = False
    feed_owner_name: str | None = None
    feed_owner_email: str | None = None
    feed_migration_mode: bool = Field(
        default=False,
        description=(
            "Podcast feed migration mode. Enable while migrating subscribers from a "
            "legacy feed: the feed then carries an itunes:new-feed-url element pointing "
            "at itself, which together with an HTTP 301 redirect at the legacy feed URL "
            "moves podcast clients to this feed. It can be left enabled harmlessly."
        ),
    )
    legacy_base_url: str | None = Field(
        default=None,
        description=(
            "Public base URL of legacy audio in the same bucket, e.g. "
            "https://podcast-files.example.org — used by the legacy sermon import to "
            "build public audio URLs. Never guessed from the archive base URL."
        ),
    )
    allow_insecure_base_url: bool = False
    """Allow an http:// base_url (local testing only)."""
    scripture_text: Literal["none", "web"] = Field(
        default="web",
        description=(
            "Inline Scripture passage text on sermon detail pages and in latest.json. "
            "web renders Public Domain World English Bible readings in collapsible "
            "sections; none disables inline Scripture text."
        ),
    )
    year_grouping: Literal["church", "calendar"] = Field(
        default="church",
        description=(
            "Group the Years browse pages by the Church Year beginning on the First "
            "Sunday in Advent, or by calendar year."
        ),
    )
    analytics_provider: Literal["umami", "plausible", "beacon"] | None = Field(
        default=None,
        description=(
            "Optional privacy-first playback analytics. Umami and Plausible load their "
            "standard cookieless script; beacon posts events to your own HTTPS endpoint "
            "with navigator.sendBeacon. Empty means no analytics anywhere."
        ),
    )
    analytics_endpoint_url: str | None = Field(
        default=None,
        description=(
            "HTTPS endpoint for playback analytics. Required for beacon (the event "
            "collector URL); optional custom host for a self-hosted Umami or Plausible."
        ),
    )
    analytics_site_id: str | None = Field(
        default=None,
        description=(
            "Site identifier for Umami (website UUID) or Plausible (domain). "
            "Required for umami and plausible; unused for beacon."
        ),
    )
    podcast_op3_prefix: bool = Field(
        default=False,
        description=(
            "Prefix podcast feed enclosure URLs with the OP3 analytics prefix "
            "(https://op3.dev/e/). OP3 is an open, privacy-first podcast download "
            "measurement service; enable only when the feed is registered there."
        ),
    )

    @field_validator("prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        value = value.lstrip("/")
        if value and not value.endswith("/"):
            value += "/"
        if ".." in value.split("/"):
            raise ValueError("prefix must not contain '..' segments")
        return value

    @field_validator("accent", "background", "surface", "text", "muted_text")
    @classmethod
    def _color(cls, value: str, info: object) -> str:
        return check_hex_color(value, getattr(info, "field_name", "color"))

    @field_validator("body_font_family", "heading_font_family")
    @classmethod
    def _font_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not FONT_NAME.fullmatch(value):
            raise ValueError("font family must be a plain sanitized font name")
        return value

    @model_validator(mode="before")
    @classmethod
    def _provider_defaults(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        values = dict(data)
        for field in (
            "region",
            "cloudfront_distribution_id",
            "endpoint_url",
            "addressing_style",
            "legacy_base_url",
            "phone_sermon_rendition",
            "phone_service_rendition",
            "phone_greeting_url",
            "analytics_endpoint_url",
            "analytics_site_id",
            "intro_asset",
            "outro_asset",
            "intro_path",
            "outro_path",
        ):
            if values.get(field) == "":
                values[field] = None
        provider = values.get("provider") or "custom"
        if provider == "r2":
            values["region"] = "auto"
        # instance_role can never authenticate against these providers, so an unset
        # or instance-role auth mode is corrected rather than always erroring.
        if provider in ("r2", "backblaze", "minio") and values.get("auth_mode") in (
            None,
            "",
            "instance_role",
        ):
            values["auth_mode"] = "access_key"
        if provider == "minio" and values.get("addressing_style") in (None, ""):
            values["addressing_style"] = "path"
        return values

    @model_validator(mode="after")
    def _validate(self) -> "StaticArchiveOptions":
        scheme = urlsplit(self.base_url).scheme
        if scheme != "https" and not (scheme == "http" and self.allow_insecure_base_url):
            raise ValueError(
                "base_url must be https:// (allow_insecure_base_url is for local tests)"
            )
        if not urlsplit(self.base_url).netloc:
            raise ValueError("base_url must be an absolute URL")
        if self.church_url is not None and urlsplit(self.church_url).scheme not in (
            "https",
            "http",
        ):
            raise ValueError("church_url must be an http(s) URL")
        if self.legacy_base_url is not None:
            legacy_parts = urlsplit(self.legacy_base_url)
            if legacy_parts.scheme != "https" or not legacy_parts.netloc:
                raise ValueError("legacy_base_url must be an absolute https:// URL")
        if self.phone_greeting_url is not None:
            greeting_parts = urlsplit(self.phone_greeting_url)
            if (
                greeting_parts.scheme != "https"
                or not greeting_parts.netloc
                or greeting_parts.username is not None
                or greeting_parts.password is not None
                or any(char.isspace() for char in self.phone_greeting_url)
            ):
                raise ValueError(
                    "phone_greeting_url must be an absolute https:// URL without credentials"
                )
        if self.analytics_provider is not None:
            if self.analytics_endpoint_url is not None:
                endpoint_parts = urlsplit(self.analytics_endpoint_url)
                if (
                    endpoint_parts.scheme != "https"
                    or not endpoint_parts.netloc
                    or endpoint_parts.username is not None
                    or endpoint_parts.password is not None
                    or any(char.isspace() for char in self.analytics_endpoint_url)
                ):
                    raise ValueError(
                        "analytics_endpoint_url must be an absolute https:// URL "
                        "without credentials"
                    )
            if self.analytics_provider == "beacon" and not self.analytics_endpoint_url:
                raise ValueError("analytics_endpoint_url is required for beacon analytics")
            if self.analytics_provider in ("umami", "plausible") and not self.analytics_site_id:
                raise ValueError(
                    f"analytics_site_id is required for {self.analytics_provider} analytics"
                )
        elif self.analytics_endpoint_url or self.analytics_site_id:
            raise ValueError(
                "analytics_endpoint_url and analytics_site_id require an analytics_provider"
            )
        if self.auth_mode == "access_key" and not (self.access_key_id and self.secret_access_key):
            raise ValueError("access_key auth_mode requires access_key_id and secret_access_key")

        endpoint = self.endpoint_url or None
        endpoint_scheme = urlsplit(endpoint).scheme if endpoint else ""
        endpoint_host = urlsplit(endpoint).netloc if endpoint else ""
        if self.provider == "aws" and endpoint:
            raise ValueError("provider aws uses AWS-native endpoints; leave endpoint_url empty")
        if self.provider in ("r2", "backblaze", "minio"):
            if self.auth_mode != "access_key":
                raise ValueError(f"provider {self.provider} requires access_key authentication")
            if not endpoint:
                raise ValueError(f"provider {self.provider} requires endpoint_url")
            if endpoint_scheme not in ("http", "https") or not endpoint_host:
                raise ValueError("endpoint_url must be an absolute http(s) URL")
            if self.provider in ("r2", "backblaze") and endpoint_scheme != "https":
                raise ValueError(f"provider {self.provider} requires an https endpoint_url")
        # WCAG AA hard rejections: body text vs both reading backgrounds.
        for surface_name, surface in (("background", self.background), ("surface", self.surface)):
            if contrast_ratio(self.text, surface) < 4.5:
                raise ValueError(
                    f"text does not meet WCAG AA contrast (4.5:1) against {surface_name}: "
                    f"{contrast_ratio(self.text, surface):.2f}:1"
                )
        return self

    @property
    def base(self) -> str:
        return self.base_url.rstrip("/")

    def logo_bytes(self) -> bytes | None:
        if self.logo_path is None:
            return None
        path = Path(self.logo_path)
        return path.read_bytes() if path.is_file() else None

    def favicon_bytes(self) -> bytes | None:
        if self.favicon_path is None:
            return None
        path = Path(self.favicon_path)
        return path.read_bytes() if path.is_file() else None

    def apple_touch_icon_bytes(self) -> bytes | None:
        if self.apple_touch_icon_path is None:
            return None
        path = Path(self.apple_touch_icon_path)
        return path.read_bytes() if path.is_file() else None

    def body_woff2_bytes(self) -> bytes | None:
        if self.body_woff2_path is None:
            return None
        path = Path(self.body_woff2_path)
        return path.read_bytes() if path.is_file() else None

    def heading_woff2_bytes(self) -> bytes | None:
        if self.heading_woff2_path is None:
            return None
        path = Path(self.heading_woff2_path)
        return path.read_bytes() if path.is_file() else None


def theme_warnings(options: StaticArchiveOptions) -> list[str]:
    """Non-fatal WCAG contrast warnings for secondary combinations."""
    warnings: list[str] = []
    for surface_name, surface in (("background", options.background), ("surface", options.surface)):
        muted = contrast_ratio(options.muted_text, surface)
        if muted < 4.5:
            warnings.append(
                f"muted_text contrast against {surface_name} is {muted:.2f}:1, below 4.5:1"
            )
        accent = contrast_ratio(options.accent, surface)
        if accent < 3.0:
            warnings.append(
                f"accent contrast against {surface_name} is {accent:.2f}:1, below the 3:1 "
                "minimum for non-text emphasis"
            )
    return warnings


def validate_or_raise(name: str, options: dict[str, object]) -> StaticArchiveOptions:
    from pydantic import ValidationError

    try:
        return StaticArchiveOptions.model_validate(options)
    except ValidationError as exc:
        raise ConfigError(f"output {name!r}: {exc}") from exc
