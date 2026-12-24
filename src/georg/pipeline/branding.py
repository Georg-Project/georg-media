# SPDX-License-Identifier: AGPL-3.0-only
"""Automatic brand rediscovery for the static archive output (ADR 0006 §7).

On every archive rebuild, when `church_url` is configured, the main website is
fetched SSRF-safely and its brand identity (church name, accent, background,
logo, favicon) is rediscovered: deterministic candidate extraction plus a
strictly grounded pick by Georg's configured local LLM, falling back to the
deterministic rules whenever no LLM is available. Successfully discovered values
are persisted into the output's current saved version, so once the main site has
ever been reachable a later outage falls back to the last-known discovered
branding instead of generic defaults. Discovery is best-effort: no failure of
the main site, the images, or the LLM ever fails a rebuild.
"""

import ipaddress
import logging
import socket
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from georg.core.assets import (
    MAX_FAVICON_BYTES,
    MAX_FONT_BYTES,
    MAX_LOGO_BYTES,
    AssetError,
    store_asset,
    validate_favicon,
    validate_font,
    validate_logo,
)
from georg.core.config import GeorgConfig, OutputConfig
from georg.core.errors import ConfigError
from georg.core.secrets import SecretResolver, resolve_with
from georg.db.module_store import make_secret_resolver
from georg.db.repositories import ModuleConfigRepository
from georg.pipeline.brand_discovery import (
    BrandSelector,
    Fetcher,
    discover_brand_full,
    fetch_brand_image,
    make_llm_selector,
)

log = logging.getLogger(__name__)
MAX_DISCOVERY_ASSET_ATTEMPTS = 3


def _llama_cpp_complete(options: dict[str, Any]) -> Callable[[str], str]:
    """A prompt→text completion backed by the shared local llama.cpp GGUF model."""
    from georg.modules.processors.format.llama_cpp import (
        LlamaModelOptions,
        shared_model,
    )

    base_fields = {k: v for k, v in options.items() if k in LlamaModelOptions.model_fields}
    model_options = LlamaModelOptions.model_validate(base_fields)

    def complete(prompt: str) -> str:
        model = shared_model(model_options)
        result = model.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=256,
        )
        choice = result["choices"][0]
        content = choice["message"]["content"]
        if not isinstance(content, str):
            raise ConfigError("local model returned no text content")
        return content

    return complete


def _is_local_endpoint(
    base_url: str,
    *,
    resolve: Callable[..., Any] = socket.getaddrinfo,
) -> bool:
    """Whether a chat endpoint is a local LLM, fail-safe. The host is resolved
    and every answer must be loopback, RFC1918/ULA-private, or link-local —
    the addressing of a genuinely local inference server. Reserved ranges (which
    include the NAT64 well-known prefix public services can be reached through)
    are not trusted, and an unresolvable name is not local either: if the worker
    itself cannot resolve the host, no direct completion is possible anyway, and
    accepting it would only open the paid-API path when a proxy resolves instead.
    A deliberately configured hosted formatter behind a private cloud link is
    indistinguishable from local inference; that configuration already pays for
    every formatted sermon through the same endpoint."""
    from urllib.parse import urlsplit

    host = (urlsplit(base_url).hostname or "").lower().rstrip(".")
    if not host:
        return False
    try:
        infos = resolve(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    addresses = {str(info[4][0]) for info in infos}
    if not addresses:
        return False
    for address in addresses:
        try:
            addr = ipaddress.ip_address(address)
        except ValueError:
            return False
        if not (addr.is_loopback or addr.is_private or addr.is_link_local):
            return False
    return True


def _openai_chat_complete(
    options: dict[str, Any], resolver: SecretResolver | None
) -> Callable[[str], str]:
    """A prompt→text completion backed by the configured OpenAI-compatible endpoint
    (typically a local llama.cpp server)."""
    from georg.llm.chat import ChatClient
    from georg.modules.processors.format.openai_chat import FormatterOptions

    try:
        formatter_options = FormatterOptions.model_validate(options)
    except Exception as exc:
        raise ConfigError(f"chat formatter options are incomplete: {exc}") from exc
    if not _is_local_endpoint(formatter_options.base_url):
        # Branding selection must never silently spend money: a hosted chat
        # endpoint (the FormatterOptions default is api.openai.com) is not a
        # local LLM, so discovery falls back to deterministic rules there.
        raise ConfigError("chat endpoint is not a local LLM; using deterministic rules")
    client = ChatClient(
        base_url=formatter_options.base_url,
        api_key=resolve_with(formatter_options.api_key, resolver),
        timeout_s=formatter_options.timeout_s,
        attempts=1,
    )

    def complete(prompt: str) -> str:
        result = client.complete(
            [{"role": "user", "content": prompt}],
            model=formatter_options.model,
            temperature=0.0,
        )
        return result.content

    return complete


def build_llm_brand_selector(
    config: GeorgConfig, resolver: SecretResolver | None = None
) -> BrandSelector | None:
    """A strictly grounded brand selector backed by Georg's configured local LLM
    (the transcript formatter), or None when no usable LLM is configured or it
    cannot be prepared — discovery then falls back to deterministic rules."""
    formatter = config.processors.formatter
    options = dict(formatter.options)
    try:
        if formatter.type == "llama_cpp":
            complete = _llama_cpp_complete(options)
        elif formatter.type == "openai_chat":
            complete = _openai_chat_complete(options, resolver)
        else:
            return None
    except Exception as exc:
        log.info("brand discovery: no local LLM available (%s); using deterministic rules", exc)
        return None
    return make_llm_selector(complete)


def _discover_image_asset(
    url: str | None,
    *,
    kind: str,
    data_dir: Path,
    fetcher: Fetcher | None,
) -> str | None:
    """Download, structurally validate, and content-addressably store a discovered
    logo/favicon; returns the logical `asset:` reference or None."""
    if not url:
        return None
    max_bytes = MAX_LOGO_BYTES if kind == "logo" else MAX_FAVICON_BYTES
    data = fetch_brand_image(url, max_bytes=max_bytes, fetcher=fetcher)
    if data is None:
        return None
    try:
        ext = (validate_logo if kind == "logo" else validate_favicon)(data)
    except (AssetError, ConfigError) as exc:
        log.info("brand discovery: discovered %s failed validation: %s", kind, exc)
        return None
    return store_asset(data_dir, data, ext)


def _discover_font_asset(
    url: str | None,
    *,
    data_dir: Path,
    fetcher: Fetcher | None,
) -> str | None:
    """Download, validate, and content-addressably store a discovered WOFF2 font."""
    if not url:
        return None
    data = fetch_brand_image(url, max_bytes=MAX_FONT_BYTES, fetcher=fetcher)
    if data is None:
        return None
    try:
        ext = validate_font(data)
    except (AssetError, ConfigError) as exc:
        log.info("brand discovery: discovered font failed validation: %s", exc)
        return None
    return store_asset(data_dir, data, ext)


def rediscover_static_archive_branding(
    config: GeorgConfig,
    sessions: sessionmaker[Session],
    target_config: OutputConfig,
    *,
    fetcher: Fetcher | None = None,
    selector: BrandSelector | None = None,
    resolve_selector: bool = True,
) -> OutputConfig:
    """Rediscover branding from `church_url` and merge it into the output's options.

    Only fields actually discovered in this run overwrite the stored configuration;
    anything undiscovered — because the main site is unreachable, the LLM is
    unavailable, or the page lacks a hint — keeps its last-known persisted value.
    Discovered values are persisted back into the current saved version so the
    fallback survives across rebuilds. Never raises for discovery failures.
    """
    if target_config.type != "static_archive":
        return target_config
    church_url = target_config.options.get("church_url")
    if not isinstance(church_url, str) or not church_url.strip():
        return target_config

    if selector is None and resolve_selector:
        try:
            selector = build_llm_brand_selector(config, make_secret_resolver(sessions))
        except Exception as exc:
            log.info("brand discovery: selector setup failed (%s); using rules", exc)
            selector = None

    try:
        hints, candidates = discover_brand_full(church_url, fetcher=fetcher, selector=selector)
    except Exception as exc:
        log.info(
            "brand discovery: %s unreachable or unusable (%s); keeping stored branding",
            church_url,
            exc,
        )
        return target_config

    updates: dict[str, Any] = {}
    if hints.church_name:
        updates["church_name"] = hints.church_name
        updates["archive_title"] = f"{hints.church_name} Sermons"
    if hints.accent:
        updates["accent"] = hints.accent
    if hints.background:
        updates["background"] = hints.background
    if hints.body_font_family:
        updates["body_font_family"] = hints.body_font_family
    if hints.heading_font_family:
        updates["heading_font_family"] = hints.heading_font_family
    if hints.body_font_size_px is not None:
        updates["body_font_size_px"] = hints.body_font_size_px

    # The LLM/deterministic pick is only the first try: a candidate that fails to
    # download or validate (an SVG header logo, an oversized PNG) must not block
    # the remaining valid candidates.
    for kind, key, picked, urls in (
        ("logo", "logo_asset", hints.logo_url, candidates.logo_urls),
        ("favicon", "favicon_asset", hints.favicon_url, candidates.favicon_urls),
        (
            "favicon",
            "apple_touch_icon_asset",
            hints.apple_touch_icon_url,
            tuple(dict.fromkeys([*candidates.apple_touch_icon_urls, *candidates.favicon_urls])),
        ),
    ):
        ordered = [u for u in dict.fromkeys([picked or "", *urls]) if u]
        for image_url in ordered:
            ref = _discover_image_asset(
                image_url, kind=kind, data_dir=config.data_dir, fetcher=fetcher
            )
            if ref:
                updates[key] = ref
                break

    for key, picked, urls, pairs, family in (
        (
            "body_woff2_asset",
            hints.body_woff2_url,
            candidates.body_woff2_urls,
            candidates.body_woff2_family_urls,
            hints.body_font_family,
        ),
        (
            "heading_woff2_asset",
            hints.heading_woff2_url,
            candidates.heading_woff2_urls,
            candidates.heading_woff2_family_urls,
            hints.heading_font_family,
        ),
    ):
        family_urls = [url for url_family, url in pairs if url_family == family]
        # The family association is security-critical: a file discovered for one
        # family must never be emitted under another family's name. Older synthetic
        # candidates without pair metadata retain the prior ordered-list behavior.
        fallback_urls = family_urls if pairs else list(urls)
        ordered = [u for u in dict.fromkeys([picked or "", *fallback_urls]) if u]
        for font_url in ordered[:MAX_DISCOVERY_ASSET_ATTEMPTS]:
            ref = _discover_font_asset(font_url, data_dir=config.data_dir, fetcher=fetcher)
            if ref:
                updates[key] = ref
                break

    # A WOFF2 asset is meaningful only for the font family it was discovered
    # with. If the main site changes family and no replacement font can be
    # fetched, clear the stale association rather than serving the old font
    # bytes under the new family name. A temporary fetch failure for an
    # unchanged family keeps the last-known matching font as intended fallback.
    for asset_key, family_key, family in (
        ("body_woff2_asset", "body_font_family", hints.body_font_family),
        ("heading_woff2_asset", "heading_font_family", hints.heading_font_family),
    ):
        if (
            family
            and family != target_config.options.get(family_key)
            and asset_key not in updates
            and target_config.options.get(asset_key)
        ):
            updates[asset_key] = None

    # Never let discovered colors break the archive's contrast validation: a dark
    # discovered background against the dark default text would make the options
    # model reject the whole configuration and fail every later rebuild. Drop the
    # fewest color updates needed to keep the merged configuration valid.
    updates = _contrast_safe_updates(target_config.options, updates)

    if not updates:
        return target_config

    merged = {**target_config.options, **updates}
    _persist_branding(sessions, target_config.name, updates)
    return target_config.model_copy(update={"options": merged})


def _persist_branding(
    sessions: sessionmaker[Session], output_name: str, updates: dict[str, Any]
) -> None:
    """Persist discovered branding as a new saved version of the output.

    Versions are immutable, so a rediscovery that changes branding saves a new
    version through the same secret-preserving path as a human edit; a run whose
    discoveries match the stored values saves nothing. A TOML-seeded or otherwise
    unregistered output simply skips persistence (the in-memory values still
    apply to this rebuild)."""
    from georg.db.module_store import save_module_version

    try:
        with sessions.begin() as session:
            repo = ModuleConfigRepository(session)
            mod = repo.by_name("output", output_name)
            if mod is None:
                return
            version = repo.current_version(mod.id)
            stored = dict(version.options)
            if all(stored.get(key) == value for key, value in updates.items()):
                return
            for key, value in updates.items():
                if value is None and key.endswith("_asset"):
                    stored.pop(key, None)
                else:
                    stored[key] = value
            save_module_version(session, mod.id, options=stored)
    except Exception as exc:
        log.warning("brand discovery: could not persist discovered branding: %s", exc)


def _archive_options_valid(options: Mapping[str, Any]) -> bool:
    """Whether the static archive options model accepts these options (including
    its WCAG contrast rules)."""
    from georg.modules.outputs.static_archive.options import StaticArchiveOptions

    # Only model fields take part in validation: image/font `_asset` references
    # are resolved to paths at construction time and are irrelevant to the
    # contrast rules, and an `asset:` reference is not a valid path value.
    try:
        validated = StaticArchiveOptions.model_validate(
            {
                k: v
                for k, v in options.items()
                if v is not None and k in StaticArchiveOptions.model_fields
            }
        )
    except Exception:
        return False
    # The options model only hard-rejects body-text contrast. Accent colors are
    # used for link text, so a white-on-white accent/background pair would render
    # invisible sermon links without ever failing validation: apply the WCAG
    # non-text floor (3:1) to that pair here.
    from georg.modules.outputs.static_archive.options import contrast_ratio

    return bool(contrast_ratio(validated.accent, validated.background) >= 3.0)


def _contrast_safe_updates(stored: Mapping[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    """Drop the fewest discovered color updates needed for the merged options to
    stay valid: both colors, then without the background, then without the accent,
    then neither. Non-color updates are never dropped."""
    if "accent" not in updates and "background" not in updates:
        return updates
    if _archive_options_valid({**stored, **updates}):
        return updates
    for drop in (("background",), ("accent",), ("accent", "background")):
        reduced = {k: v for k, v in updates.items() if k not in drop}
        if _archive_options_valid({**stored, **reduced}):
            log.info(
                "brand discovery: dropped discovered %s to keep archive contrast valid",
                " and ".join(drop),
            )
            return reduced
    log.info("brand discovery: discovered colors rejected; archive contrast validation fails")
    return {k: v for k, v in updates.items() if k not in ("accent", "background")}
