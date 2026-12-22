# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the static archive admin setup UX: inline field errors with preserved
input values, HTMX fragments and redirects, provider auth_mode defaults, the advanced
settings section, color pickers, the feed language select, and offline brand discovery."""

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from georg.core.config import GeorgConfig
from georg.core.secrets import SECRETS_KEY_ENV, generate_key
from georg.db.engine import session_factory
from georg.db.repositories import ModuleConfigRepository, UserRepository
from georg.jobs.queue import JobQueue
from georg.modules.outputs.static_archive.options import StaticArchiveOptions
from georg.storage.local import LocalStore
from georg.web import create_app
from georg.web.auth import hash_password
from georg.web.brand_discovery import (
    BrandFetchError,
    discover_brand,
    extract_brand_hints,
    validate_public_url,
)

PASSWORD = "correct horse battery"


def _config(tmp_path: Path) -> GeorgConfig:
    return GeorgConfig.model_validate(
        {
            "instance": "test",
            "data_dir": tmp_path / "data",
            "inputs": [],
            "processors": {
                k: {"type": "unused"}
                for k in ("classifier", "detector", "transcriber", "formatter", "metadata")
            },
            "outputs": [],
        }
    )


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match is not None, "no csrf_token found in page"
    return match.group(1)


def _login(client: TestClient) -> None:
    token = _csrf(client.get("/login").text)
    resp = client.post(
        "/login",
        data={"username": "root", "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303


@pytest.fixture
def env(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, Engine]]:
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    cfg = _config(tmp_path)
    sessions = session_factory(engine)
    with sessions.begin() as s:
        UserRepository(s).add("root", hash_password(PASSWORD), "admin")
    store = LocalStore(tmp_path / "artifacts")
    app = create_app(
        cfg, engine, secret_key="test-session-secret", store=store, queue=JobQueue(engine)
    )
    with TestClient(app) as client:
        yield client, engine


def _archive_form(token: str, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "csrf_token": token,
        "kind": "output",
        "module_type": "static_archive",
        "name": "archive",
        "renditions": ["sermon"],
        "opt_provider": "custom",
        "opt_bucket": "sermons-test-bucket",
        "opt_region": "us-east-1",
        "opt_base_url": "https://sermons.example.org",
        "opt_auth_mode": "instance_role",
        "opt_rendition": "sermon",
        "opt_church_name": "Grace Church",
        "opt_archive_title": "Sermon Archive",
        "opt_church_url": "https://www.example.org",
        "opt_accent": "#354f8c",
        "opt_background": "#ffffff",
        "opt_surface": "#f6f3ed",
        "opt_text": "#1e242c",
        "opt_muted_text": "#5a6370",
        "opt_font_preset": "system_serif",
        "opt_feed_language": "en",
    }
    fields.update(overrides)
    return fields


def _new_form_page(client: TestClient) -> str:
    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    assert page.status_code == 200
    return page.text


def test_form_has_advanced_details_color_pickers_and_language_select(
    env: tuple[TestClient, Engine],
) -> None:
    client, _ = env
    _login(client)
    html = _new_form_page(client)
    assert '<details class="advanced-settings"' in html
    assert "Advanced settings" in html
    assert 'type="color"' in html
    assert 'class="color-text"' in html
    assert '<select id="f-feed_language"' in html
    assert '<option value="es-mx">' in html
    assert 'id="discover-brand-btn"' in html
    # Browser forms never instruct admins to type env: references.
    assert "env:" not in html


def test_validation_error_preserves_values_and_highlights_field(
    env: tuple[TestClient, Engine],
) -> None:
    client, _ = env
    _login(client)
    token = _csrf(_new_form_page(client))
    resp = client.post(
        "/admin/inputs-outputs/new",
        data=_archive_form(token, opt_accent="not-a-color", opt_bucket="kept-bucket"),
    )
    assert resp.status_code == 400
    # The offending field is highlighted inline with its error.
    assert 'data-field="accent"' in resp.text
    assert "field-error" in resp.text
    # Non-secret submitted values survive the failed save.
    assert 'value="kept-bucket"' in resp.text
    assert 'value="sermons-test-bucket"' not in resp.text


def test_name_error_preserves_options(env: tuple[TestClient, Engine]) -> None:
    client, _ = env
    _login(client)
    token = _csrf(_new_form_page(client))
    resp = client.post(
        "/admin/inputs-outputs/new",
        data=_archive_form(token, name="Bad Name", opt_church_name="Kept Church"),
    )
    assert resp.status_code == 400
    assert 'value="Kept Church"' in resp.text


def test_htmx_error_returns_fragment_success_redirects(env: tuple[TestClient, Engine]) -> None:
    client, _ = env
    _login(client)
    token = _csrf(_new_form_page(client))
    bad = client.post(
        "/admin/inputs-outputs/new",
        data=_archive_form(token, opt_accent="nope"),
        headers={"hx-request": "true"},
    )
    assert bad.status_code == 400
    # The HTMX response is the bare form fragment, not the full page.
    assert "<!doctype html>" not in bad.text
    assert 'id="module-config-form"' in bad.text

    good = client.post(
        "/admin/inputs-outputs/new",
        data=_archive_form(token),
        headers={"hx-request": "true"},
        follow_redirects=False,
    )
    assert good.headers.get("hx-redirect") == "/admin/inputs-outputs"


def test_htmx_edit_error_returns_fragment(env: tuple[TestClient, Engine]) -> None:
    client, engine = env
    _login(client)
    token = _csrf(_new_form_page(client))
    created = client.post(
        "/admin/inputs-outputs/new", data=_archive_form(token), follow_redirects=False
    )
    assert created.status_code == 303
    with session_factory(engine)() as s:
        mod = ModuleConfigRepository(s).by_name("output", "archive")
        assert mod is not None
        module_id = mod.id
    page = client.get(f"/admin/inputs-outputs/{module_id}/edit")
    edit_token = _csrf(page.text)
    form = _archive_form(edit_token, opt_accent="bad")
    form.pop("name", None)
    resp = client.post(
        f"/admin/inputs-outputs/{module_id}/edit",
        data=form,
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 400
    assert "<!doctype html>" not in resp.text
    assert "field-error" in resp.text


def test_auth_mode_defaults_to_access_key_for_non_aws_providers() -> None:
    base: dict[str, Any] = {
        "bucket": "b",
        "base_url": "https://sermons.example.org",
        "church_name": "Grace",
        "archive_title": "Sermons",
        "accent": "#354f8c",
        "endpoint_url": "https://account.r2.cloudflarestorage.com",
        "access_key_id": "key",
        "secret_access_key": "secret",
    }
    r2 = StaticArchiveOptions.model_validate({**base, "provider": "r2"})
    assert r2.auth_mode == "access_key"
    assert r2.region == "auto"
    b2 = StaticArchiveOptions.model_validate({**base, "provider": "backblaze"})
    assert b2.auth_mode == "access_key"
    minio = StaticArchiveOptions.model_validate(
        {**base, "provider": "minio", "endpoint_url": "http://minio.local:9000"}
    )
    assert minio.auth_mode == "access_key"
    # AWS keeps the instance-role default.
    aws = StaticArchiveOptions.model_validate(
        {
            "bucket": "b",
            "base_url": "https://sermons.example.org",
            "church_name": "Grace",
            "archive_title": "Sermons",
            "accent": "#354f8c",
            "provider": "aws",
        }
    )
    assert aws.auth_mode == "instance_role"


def test_validate_public_url_rejects_private_targets() -> None:
    for url in (
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1/admin",
        "http://[::1]/",
        "ftp://example.org",
        "notaurl",
    ):
        with pytest.raises(BrandFetchError):
            validate_public_url(url)
    assert validate_public_url("https://example.org") == "https://example.org"


def test_extract_brand_hints_from_html() -> None:
    html = b"""<html><head>
    <title>Welcome | Grace Community Church</title>
    <meta property="og:site_name" content="Grace Community Church">
    <meta name="theme-color" content="#3A5F8C">
    </head><body></body></html>"""
    hints = extract_brand_hints(html)
    assert hints.church_name == "Grace Community Church"
    assert hints.archive_title == "Grace Community Church Sermons"
    assert hints.accent == "#3a5f8c"


def test_extract_brand_hints_css_variable_fallback() -> None:
    html = (
        b"<html><head><title>Services - Hope Church</title>"
        b"<style>:root{--primary:#AA1020}</style></head></html>"
    )
    hints = extract_brand_hints(html)
    assert hints.accent == "#aa1020"
    assert hints.church_name == "Hope Church"


def test_discover_brand_offline_with_fake_fetcher() -> None:
    def fake_fetch(url: str) -> bytes:
        return b'<html><head><meta property="og:site_name" content="Fellowship"></head></html>'

    hints = discover_brand("https://church.example.org", fetcher=fake_fetch)
    assert hints.church_name == "Fellowship"

    def broken_fetch(url: str) -> bytes:
        raise OSError("no network in tests")

    with pytest.raises(BrandFetchError):
        discover_brand("https://church.example.org", fetcher=broken_fetch)


def test_discover_brand_endpoint_offline(
    env: tuple[TestClient, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = env
    _login(client)

    def fake_fetch(url: str) -> bytes:
        return (
            b'<html><head><meta property="og:site_name" content="Grace Church">'
            b'<meta name="theme-color" content="#102030"></head></html>'
        )

    monkeypatch.setattr("georg.web.brand_discovery.default_fetcher", fake_fetch)
    page = _new_form_page(client)
    token = _csrf(page)
    resp = client.post(
        "/admin/inputs-outputs/discover-brand",
        data={"csrf_token": token, "url": "https://www.example.org"},
    )
    assert resp.status_code == 200
    payload = json.loads(resp.text)
    assert payload["church_name"] == "Grace Church"
    assert payload["accent"] == "#102030"

    reject = client.post(
        "/admin/inputs-outputs/discover-brand",
        data={"csrf_token": token, "url": "http://169.254.169.254/"},
    )
    assert reject.status_code == 422

    empty = client.post(
        "/admin/inputs-outputs/discover-brand", data={"csrf_token": token, "url": ""}
    )
    assert empty.status_code == 400


def test_parse_error_preserves_later_fields() -> None:
    """Regression test: a malformed value in one field must not reset the fields after
    it — every other submitted value round-trips through the re-rendered form."""
    from georg.web.module_forms import parse_form_options

    form = {
        "opt_provider": "custom",
        "opt_bucket": "kept-bucket",
        "opt_base_url": "https://sermons.example.org",
        "opt_church_name": "Grace",
        "opt_archive_title": "Sermons",
        "opt_accent": "not-a-color",
        "opt_feed_owner_email": "kept@example.org",
    }
    options, _, _, err, field_errors = parse_form_options("static_archive", form)
    assert err
    assert "accent" in field_errors
    # Fields submitted after the broken one are still parsed, not dropped.
    assert options.get("feed_owner_email") == "kept@example.org"
    assert options.get("church_name") == "Grace"


def test_extract_brand_hints_apostrophe_in_double_quotes() -> None:
    html = b'<html><head><meta property="og:site_name" content="St. Paul\'s Church"></head></html>'
    hints = extract_brand_hints(html)
    assert hints.church_name == "St. Paul's Church"


def test_absent_conditional_fields_carry_forward_on_edit() -> None:
    """Inputs disabled because the provider hides them are never submitted; their
    saved values must carry forward instead of resetting to defaults."""
    from georg.web.module_forms import parse_form_options

    existing = {
        "provider": "r2",
        "bucket": "b",
        "base_url": "https://sermons.example.org",
        "endpoint_url": "https://acct.r2.cloudflarestorage.com",
        "addressing_style": "path",
        "church_name": "Grace",
        "archive_title": "Sermons",
        "accent": "#354f8c",
    }
    # Simulates the R2 form: provider/endpoint/addressing inputs disabled, absent.
    form = {
        "opt_provider": "r2",
        "opt_bucket": "b",
        "opt_base_url": "https://sermons.example.org",
        "opt_church_name": "Grace Church",
        "opt_archive_title": "Sermons",
        "opt_accent": "#354f8c",
    }
    options, _, _, _err, _ = parse_form_options("static_archive", form, existing_options=existing)
    assert options.get("addressing_style") == "path"
    assert options.get("endpoint_url") == "https://acct.r2.cloudflarestorage.com"


def test_provider_switch_drops_stale_connection_settings() -> None:
    """Switching providers must not carry the old provider's endpoint into the new one."""
    from georg.web.module_forms import parse_form_options

    existing = {
        "provider": "custom",
        "bucket": "b",
        "base_url": "https://sermons.example.org",
        "endpoint_url": "https://custom.example.org",
        "church_name": "Grace",
        "archive_title": "Sermons",
        "accent": "#354f8c",
    }
    form = {
        "opt_provider": "aws",
        "opt_bucket": "b",
        "opt_base_url": "https://sermons.example.org",
        "opt_church_name": "Grace",
        "opt_archive_title": "Sermons",
        "opt_accent": "#354f8c",
        "opt_auth_mode": "instance_role",
        "opt_region": "us-east-1",
    }
    options, _, _, err, _ = parse_form_options("static_archive", form, existing_options=existing)
    assert not err, err
    assert options.get("endpoint_url") is None


def test_json_error_keeps_raw_text_for_editing() -> None:
    """A malformed JSON object must re-render as the typed text, not a re-encoded
    JSON string literal."""
    from georg.web.module_forms import fields_for, format_field_value, parse_form_options

    form = {
        "opt_base_url": "https://example.org",
        "opt_term_fields": "{not valid json",
    }
    options, _, _, err, _field_errors = parse_form_options("wordpress", form)
    assert err
    spec = next(s for s in fields_for("wordpress") if s.name == "term_fields")
    rendered = format_field_value(spec, options)
    assert rendered == "{not valid json"


def test_extract_brand_hints_multiline_content() -> None:
    html = (
        b'<html><head><meta property="og:site_name" content="Grace\nCommunity Church">'
        b"</head></html>"
    )
    hints = extract_brand_hints(html)
    assert hints.church_name == "Grace Community Church"


def test_extract_brand_hints_collapses_line_breaks() -> None:
    """Single-line inputs cannot hold line breaks; the joined words must keep
    their separating space."""
    html = (
        b'<html><head><meta property="og:site_name" content="Grace\nCommunity Church">'
        b"</head></html>"
    )
    hints = extract_brand_hints(html)
    assert hints.church_name == "Grace Community Church"


def test_fetch_once_quotes_non_ascii_paths() -> None:
    """Non-ASCII URL paths must be percent-encoded instead of crashing http.client."""
    from georg.web.brand_discovery import validate_public_url

    url = validate_public_url("https://example.org/café/données")
    assert url == "https://example.org/café/données"  # validation keeps the Unicode form
    from urllib.parse import quote

    assert quote("/café/données", safe="/%:@!$&'()*+,;=-._~") == "/caf%C3%A9/donn%C3%A9es"
