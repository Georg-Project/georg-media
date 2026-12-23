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

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from georg.core.assets import (
    MAX_FAVICON_BYTES,
    MAX_LOGO_BYTES,
    AssetError,
    store_asset,
    validate_favicon,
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
    discover_brand,
    fetch_brand_image,
    make_llm_selector,
)

log = logging.getLogger(__name__)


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


def _openai_chat_complete(
    options: dict[str, Any], resolver: SecretResolver | None
) -> Callable[[str], str]:
    """A prompt→text completion backed by the configured OpenAI-compatible endpoint
    (typically a local llama.cpp server)."""
    from georg.llm.chat import ChatClient

    base_url = str(options.get("base_url") or "").strip()
    model = str(options.get("model") or "").strip()
    api_key = str(options.get("api_key") or "")
    if not base_url or not model or not api_key:
        raise ConfigError("chat formatter is missing base_url, model, or api_key")
    client = ChatClient(
        base_url=base_url,
        api_key=resolve_with(api_key, resolver),
        timeout_s=float(options.get("timeout_s") or 120.0),
        attempts=1,
    )

    def complete(prompt: str) -> str:
        result = client.complete(
            [{"role": "user", "content": prompt}],
            model=model,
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
        hints = discover_brand(church_url, fetcher=fetcher, selector=selector)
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
    logo_ref = _discover_image_asset(
        hints.logo_url, kind="logo", data_dir=config.data_dir, fetcher=fetcher
    )
    if logo_ref:
        updates["logo_asset"] = logo_ref
    favicon_ref = _discover_image_asset(
        hints.favicon_url, kind="favicon", data_dir=config.data_dir, fetcher=fetcher
    )
    if favicon_ref:
        updates["favicon_asset"] = favicon_ref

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
            stored.update(updates)
            save_module_version(session, mod.id, options=stored)
    except Exception as exc:
        log.warning("brand discovery: could not persist discovered branding: %s", exc)
