# SPDX-License-Identifier: AGPL-3.0-only
"""Admin UI tests for the `static_archive` output (ADR 0006 PR 2): branding asset
uploads, theme validation, connection check wiring, rebuild triggers, RBAC and CSRF."""

import re
import struct
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from georg.core.config import GeorgConfig, OutputConfig
from georg.core.secrets import SECRETS_KEY_ENV, generate_key
from georg.db.engine import session_factory
from georg.db.repositories import ModuleConfigRepository, UserRepository
from georg.jobs.queue import JobQueue
from georg.pipeline.service import REBUILD_OUTPUT
from georg.storage.local import LocalStore
from georg.web import create_app
from georg.web.auth import hash_password

PASSWORD = "correct horse battery"


def _png(width: int = 4, height: int = 4) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\x00\xff" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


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


def _login(client: TestClient, username: str) -> None:
    page = client.get("/login")
    token = _csrf(page.text)
    resp = client.post(
        "/login",
        data={"username": username, "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303


@pytest.fixture
def env(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, Engine, GeorgConfig]]:
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    cfg = _config(tmp_path)
    sessions = session_factory(engine)
    with sessions.begin() as s:
        users = UserRepository(s)
        users.add("root", hash_password(PASSWORD), "admin")
        users.add("view", hash_password(PASSWORD), "viewer")
    store = LocalStore(tmp_path / "artifacts")
    app = create_app(
        cfg, engine, secret_key="test-session-secret", store=store, queue=JobQueue(engine)
    )
    with TestClient(app) as client:
        yield client, engine, cfg


def _archive_form(token: str, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "csrf_token": token,
        "kind": "output",
        "module_type": "static_archive",
        "name": "archive",
        "renditions": ["sermon"],
        "transcript": "1",
        "opt_provider": "custom",
        "opt_bucket": "sermons-test-bucket",
        "opt_region": "us-east-1",
        "opt_prefix": "",
        "opt_base_url": "https://sermons.example.org",
        "opt_timezone": "",
        "opt_cloudfront_distribution_id": "",
        "opt_endpoint_url": "",
        "opt_addressing_style": "",
        "opt_auth_mode": "instance_role",
        "opt_access_key_id": "",
        "opt_secret_access_key": "",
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
        "opt_feed_title": "",
        "opt_feed_description": "",
        "opt_feed_language": "en",
        "opt_feed_owner_email": "",
        "opt_feed_migration_mode": "false",
        "opt_legacy_base_url": "",
    }
    fields.update(overrides)
    return fields


def _create_archive(client: TestClient, **overrides: Any) -> None:
    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    assert page.status_code == 200
    token = _csrf(page.text)
    resp = client.post(
        "/admin/inputs-outputs/new",
        data=_archive_form(token, **overrides),
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:2000]


def _module(engine: Engine, name: str = "archive") -> Any:
    with session_factory(engine)() as s:
        mod = ModuleConfigRepository(s).by_name("output", name)
        assert mod is not None
        return mod


def test_static_archive_in_type_choices(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, _, _ = env
    _login(client, "root")
    page = client.get("/admin/inputs-outputs")
    assert "Static sermon archive" in page.text
    form = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    assert "public" in form.text.lower()
    # Branding is auto-discovered from the main website on rebuild: the form no
    # longer prompts for logo, favicon, colors, or names (stored values remain
    # as fallback and crafted multipart posts are still accepted).
    assert "Logo image" not in form.text
    assert 'id="f-accent"' not in form.text
    # Runtime-resolved path fields are never offered to the browser.
    assert "opt_logo_path" not in form.text
    assert "opt_favicon_path" not in form.text
    assert "opt_allow_insecure_base_url" not in form.text


def test_phone_fields_are_exposed_and_saved(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, _ = env
    _login(client, "root")
    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    assert 'name="opt_phone_sermon_rendition"' in page.text
    assert 'name="opt_phone_service_rendition"' in page.text
    assert 'name="opt_phone_limit"' in page.text
    assert 'name="opt_phone_greeting_url"' in page.text

    _create_archive(
        client,
        opt_phone_sermon_rendition="sermon_phone",
        opt_phone_service_rendition="service_phone",
        opt_phone_limit="25",
        opt_phone_greeting_url="https://media.example.org/greeting.mp3",
    )
    mod = _module(engine)
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert ver.options["phone_sermon_rendition"] == "sermon_phone"
    assert ver.options["phone_service_rendition"] == "service_phone"
    assert ver.options["phone_limit"] == 25
    assert ver.options["phone_greeting_url"] == "https://media.example.org/greeting.mp3"
    assert set(ver.renditions) == {"sermon", "sermon_phone", "service_phone"}

    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(
            token,
            renditions=["sermon", "sermon_phone", "service_phone"],
            opt_phone_sermon_rendition="",
            opt_phone_service_rendition="",
            opt_phone_limit="0",
            opt_phone_greeting_url="",
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:2000]
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert ver.options["phone_sermon_rendition"] is None
    assert ver.options["phone_service_rendition"] is None
    assert set(ver.renditions) == {"sermon"}


def test_phone_fields_validate_renditions_and_greeting_url(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, _, _ = env
    _login(client, "root")
    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    token = _csrf(page.text)
    resp = client.post(
        "/admin/inputs-outputs/new",
        data=_archive_form(token, opt_phone_sermon_rendition="missing"),
    )
    assert resp.status_code == 400
    assert "Unknown rendition" in resp.text

    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    token = _csrf(page.text)
    resp = client.post(
        "/admin/inputs-outputs/new",
        data=_archive_form(token, opt_phone_greeting_url="http://media.example.org/greeting.mp3"),
    )
    assert resp.status_code == 400
    assert "phone_greeting_url" in resp.text


def test_create_with_logo_and_favicon(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, cfg = env
    _login(client, "root")
    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    token = _csrf(page.text)
    logo = _png()
    favicon = _png(16, 16)
    resp = client.post(
        "/admin/inputs-outputs/new",
        data=_archive_form(token),
        files={
            "asset_logo": ("logo.png", logo, "image/png"),
            "asset_favicon": ("favicon.png", favicon, "image/png"),
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:2000]
    with session_factory(engine)() as s:
        mod = ModuleConfigRepository(s).by_name("output", "archive")
        assert mod is not None
        ver = ModuleConfigRepository(s).current_version(mod.id)
    logo_ref = ver.options.get("logo_asset")
    favicon_ref = ver.options.get("favicon_asset")
    assert isinstance(logo_ref, str) and logo_ref.startswith("asset:")
    assert isinstance(favicon_ref, str) and favicon_ref.startswith("asset:")
    digest = logo_ref.split(":")[1]
    stored = cfg.data_dir / "output-assets" / f"{digest}.png"
    assert stored.read_bytes() == logo


def test_upload_replace_and_clear_logo(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _cfg = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)

    # Upload a logo on edit.
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    logo = _png()
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token),
        files={"asset_logo": ("logo.png", logo, "image/png")},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:2000]
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod.id)
        first_ref = ver.options["logo_asset"]

    # Replace it: a different image yields a different content-addressed reference.
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    logo2 = _png(8, 8)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token),
        files={"asset_logo": ("logo2.png", logo2, "image/png")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod.id)
        second_ref = ver.options["logo_asset"]
    assert second_ref != first_ref

    # Edit without a new file keeps the current asset.
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert ver.options["logo_asset"] == second_ref

    # Clear removes the reference.
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    fields = _archive_form(token)
    fields["clear_asset_logo"] = "1"
    resp = client.post(f"/admin/inputs-outputs/{mod.id}/edit", data=fields, follow_redirects=False)
    assert resp.status_code == 303
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert "logo_asset" not in ver.options


def test_discovery_managed_branding_survives_unrelated_admin_edit(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, _cfg = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)
    discovered = {
        "apple_touch_icon_asset": "asset:" + "a" * 64 + ":png",
        "body_woff2_asset": "asset:" + "b" * 64 + ":woff2",
        "heading_woff2_asset": "asset:" + "c" * 64 + ":woff2",
        "body_font_family": "Source Serif 4",
        "heading_font_family": "Inter Display",
        "body_font_size_px": 17,
    }
    with session_factory(engine).begin() as s:
        repo = ModuleConfigRepository(s)
        ver = repo.current_version(mod.id)
        repo.add_version(
            mod.id,
            options={**ver.options, **discovered},
            renditions=ver.renditions,
            transcript=ver.transcript,
        )

    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token),
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:2000]
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod.id)
    for key, value in discovered.items():
        assert ver.options[key] == value


def test_svg_and_malformed_uploads_rejected(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)

    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token),
        files={"asset_logo": ("logo.svg", svg, "image/svg+xml")},
    )
    assert resp.status_code == 400
    assert "PNG or WebP" in resp.text

    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token),
        files={"asset_logo": ("logo.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 4, "image/png")},
    )
    assert resp.status_code == 400

    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token),
        files={
            "asset_logo": ("big.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * (256 * 1024), "image/png")
        },
    )
    assert resp.status_code == 400
    assert "256 KiB" in resp.text


def test_access_key_secrets_encrypted(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(
        client,
        opt_auth_mode="access_key",
        opt_access_key_id="AKIAEXAMPLETEST",
        opt_secret_access_key="super-secret-key-material",
    )
    with session_factory(engine)() as s:
        mod = ModuleConfigRepository(s).by_name("output", "archive")
        assert mod is not None
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert ver.secrets_ciphertext is not None
    assert "super-secret-key-material" not in str(ver.options)
    assert ver.options["access_key_id"] == "dbsecret:"
    edit = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    assert "super-secret-key-material" not in edit.text
    assert "Saved in Georg" in edit.text


def test_theme_contrast_rejection_and_warning(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)

    # Body text below 4.5:1 against the background is rejected outright.
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token, opt_text="#ffffff"),
    )
    assert resp.status_code == 400
    assert "contrast" in resp.text.lower()

    # Invalid hex is rejected.
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token, opt_accent="blue"),
    )
    assert resp.status_code == 400

    # Low-contrast muted text saves but warns on the next form render.
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token, opt_muted_text="#f9f9f9"),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    assert "muted_text contrast" in page.text

    # Curated font preset persists.
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(_csrf(page.text), opt_font_preset="classic_pairing"),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert ver.options["font_preset"] == "classic_pairing"


def _rebuild_jobs(engine: Engine) -> list[Any]:
    return JobQueue(engine).list(kind=REBUILD_OUTPUT) if hasattr(JobQueue, "list") else []


def test_branding_save_enqueues_rebuild(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)

    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token, opt_accent="#003399"),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == REBUILD_OUTPUT]
    assert len(jobs) == 1
    assert jobs[0].payload["output"] == "archive"

    # Saving again without branding changes does not enqueue another rebuild.
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token, opt_accent="#003399"),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == REBUILD_OUTPUT]
    assert len(jobs) == 1


def test_bulletin_toggle_enqueues_rebuild(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)

    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token, opt_include_bulletin_pdf="on"),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == REBUILD_OUTPUT]
    assert len(jobs) == 1


def test_analytics_save_enqueues_rebuild(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)

    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(
            token,
            opt_analytics_provider="beacon",
            opt_analytics_endpoint_url="https://analytics.example.org/collect",
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == REBUILD_OUTPUT]
    assert len(jobs) == 1


def test_op3_toggle_enqueues_rebuild(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)

    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token, opt_podcast_op3_prefix="on"),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == REBUILD_OUTPUT]
    assert len(jobs) == 1


def test_unchanged_legacy_save_without_bulletin_key_enqueues_no_rebuild(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    """Options saved before `include_bulletin_pdf` existed lack the key; an
    unchanged save must not count the missing key as a change to `False`."""
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)
    queue = JobQueue(engine)
    for job in queue.list():
        queue.cancel(job.id)

    with session_factory(engine)() as s:
        repo = ModuleConfigRepository(s)
        ver = repo.current_version(mod.id)
        legacy_options = {k: v for k, v in ver.options.items() if k != "include_bulletin_pdf"}
        repo.add_version(
            mod.id,
            options=legacy_options,
            renditions=ver.renditions,
            transcript=ver.transcript,
            secrets_ciphertext=ver.secrets_ciphertext,
        )
        s.commit()

    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    active = [
        j
        for j in JobQueue(engine).list()
        if j.kind == REBUILD_OUTPUT and j.status in ("queued", "running")
    ]
    assert active == []


def test_rebuild_button_enqueues_once(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)

    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    assert "Rebuild archive" in page.text
    token = _csrf(page.text)
    for expected in (1, 1):  # second press dedups against the active job
        resp = client.post(
            f"/admin/inputs-outputs/{mod.id}/rebuild",
            data={"csrf_token": token},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        jobs = [j for j in JobQueue(engine).list() if j.kind == REBUILD_OUTPUT]
        assert len(jobs) == expected


def test_admin_only_and_csrf(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)
    client.get("/logout") if client.get("/logout").status_code else None

    _login(client, "view")
    assert client.get(f"/admin/inputs-outputs/{mod.id}/edit").status_code == 403
    page = client.get("/login")
    token = _csrf(page.text)
    assert (
        client.post(
            f"/admin/inputs-outputs/{mod.id}/rebuild",
            data={"csrf_token": token},
        ).status_code
        == 403
    )

    _login(client, "root")
    # Missing CSRF token is rejected even for an admin.
    assert client.post(f"/admin/inputs-outputs/{mod.id}/rebuild", data={}).status_code == 403
    client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    assert (
        client.post(
            f"/admin/inputs-outputs/{mod.id}/edit",
            data=_archive_form("wrong-token"),
        ).status_code
        == 403
    )


def test_connection_check_offered(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    assert "Test connection" in page.text


def test_connection_check_result_no_secret_leak(
    env: tuple[TestClient, Engine, GeorgConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    from georg.core.checks import CheckResult

    client, _engine, _cfg2 = env
    _login(client, "root")

    class FakeOutput:
        def check(self) -> CheckResult:
            return CheckResult(True, "Connected to the archive bucket 'sermons-test-bucket'.")

    monkeypatch.setattr("georg.web.modules_admin.build_output", lambda *a, **k: FakeOutput())
    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    token = _csrf(page.text)
    resp = client.post(
        "/admin/inputs-outputs/test",
        data=_archive_form(
            token,
            name="test",
            opt_auth_mode="access_key",
            opt_access_key_id="AKIAEXAMPLETEST",
            opt_secret_access_key="super-secret-key-material",
        ),
    )
    assert resp.status_code == 200
    assert "Connected to the archive" in resp.text
    assert "super-secret-key-material" not in resp.text


def test_restore_enqueues_rebuild(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)
    # Change branding once so there are two versions.
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(_csrf(page.text), opt_accent="#003399"),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with session_factory(engine)() as s:
        versions = ModuleConfigRepository(s).versions(mod.id)
        v1 = versions[-1]
    # Clear the rebuild job the branding save already queued, so the restore's own
    # trigger is observable.
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM jobs")
    hist = client.get(f"/admin/inputs-outputs/{mod.id}/history")
    token = _csrf(hist.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/restore/{v1.id}",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == REBUILD_OUTPUT]
    assert len(jobs) == 1


def test_toml_imported_logo_path_preserved_on_edit(
    tmp_path: Path, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server-side (TOML) logo_path is never offered to the browser, but editing the
    output must not silently drop it."""
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    cfg = GeorgConfig.model_validate(
        {
            "instance": "test",
            "data_dir": tmp_path / "data",
            "inputs": [],
            "processors": {
                k: {"type": "unused"}
                for k in ("classifier", "detector", "transcriber", "formatter", "metadata")
            },
            "outputs": [
                {
                    "name": "archive",
                    "type": "static_archive",
                    "renditions": ["sermon"],
                    "options": {
                        "bucket": "b",
                        "region": "us-east-1",
                        "base_url": "https://sermons.example.org",
                        "church_name": "Grace",
                        "archive_title": "Sermons",
                        "accent": "#354f8c",
                        "logo_path": "/srv/branding/logo.png",
                    },
                }
            ],
        }
    )
    sessions = session_factory(engine)
    with sessions.begin() as s:
        UserRepository(s).add("root", hash_password(PASSWORD), "admin")
    app = create_app(
        cfg,
        engine,
        secret_key="test-session-secret",
        store=LocalStore(tmp_path / "artifacts"),
        queue=JobQueue(engine),
    )
    with TestClient(app) as client:
        _login(client, "root")
        mod = _module(engine)
        page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
        assert "opt_logo_path" not in page.text
        resp = client.post(
            f"/admin/inputs-outputs/{mod.id}/edit",
            data=_archive_form(_csrf(page.text), opt_accent="#003399"),
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text[:2000]
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert ver.options["logo_path"] == "/srv/branding/logo.png"


def test_clear_logo_drops_carried_forward_path(
    tmp_path: Path, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clearing the logo must not let a carried-forward TOML logo_path resurrect it."""
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    cfg = GeorgConfig.model_validate(
        {
            "instance": "test",
            "data_dir": tmp_path / "data",
            "inputs": [],
            "processors": {
                k: {"type": "unused"}
                for k in ("classifier", "detector", "transcriber", "formatter", "metadata")
            },
            "outputs": [
                {
                    "name": "archive",
                    "type": "static_archive",
                    "renditions": ["sermon"],
                    "options": {
                        "bucket": "b",
                        "region": "us-east-1",
                        "base_url": "https://sermons.example.org",
                        "church_name": "Grace",
                        "archive_title": "Sermons",
                        "accent": "#354f8c",
                        "logo_path": "/srv/branding/logo.png",
                    },
                }
            ],
        }
    )
    sessions = session_factory(engine)
    with sessions.begin() as s:
        UserRepository(s).add("root", hash_password(PASSWORD), "admin")
    app = create_app(
        cfg,
        engine,
        secret_key="test-session-secret",
        store=LocalStore(tmp_path / "artifacts"),
        queue=JobQueue(engine),
    )
    with TestClient(app) as client:
        _login(client, "root")
        mod = _module(engine)
        page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
        fields = _archive_form(_csrf(page.text))
        fields["clear_asset_logo"] = "1"
        resp = client.post(
            f"/admin/inputs-outputs/{mod.id}/edit", data=fields, follow_redirects=False
        )
        assert resp.status_code == 303, resp.text[:2000]
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert "logo_asset" not in ver.options
    assert "logo_path" not in ver.options


def test_nullable_choice_defaults_to_unset(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)  # posts opt_addressing_style as "" -> stays unset
    with session_factory(engine)() as s:
        mod = ModuleConfigRepository(s).by_name("output", "archive")
        assert mod is not None
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert ver.options.get("addressing_style") is None
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    assert "(default)" in page.text


def test_provider_preset_r2_form_roundtrip(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    assert "AWS S3" in page.text
    assert "Cloudflare R2" in page.text
    assert "Backblaze B2" in page.text
    assert "MinIO" in page.text
    assert "Custom S3-compatible" in page.text
    assert "https://&lt;account_id&gt;.r2.cloudflarestorage.com" in page.text

    _create_archive(
        client,
        opt_provider="r2",
        opt_region="",
        opt_endpoint_url="https://account123.r2.cloudflarestorage.com",
        opt_auth_mode="access_key",
        opt_access_key_id="r2-key-id",
        opt_secret_access_key="r2-secret-key",
        opt_cloudfront_distribution_id="",
    )
    with session_factory(engine)() as s:
        mod = ModuleConfigRepository(s).by_name("output", "archive")
        assert mod is not None
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert ver.options["provider"] == "r2"
    assert ver.options["region"] == "auto"
    assert ver.options["endpoint_url"] == "https://account123.r2.cloudflarestorage.com"
    assert ver.options["cloudfront_distribution_id"] is None

    edit = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    assert 'value="r2" selected' in edit.text
    assert "r2-secret-key" not in edit.text


def test_feed_migration_form_roundtrip(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    assert "migrating subscribers from a legacy feed" in page.text
    assert "opt_feed_migration_mode" in page.text
    assert "opt_legacy_base_url" in page.text

    _create_archive(
        client,
        opt_feed_migration_mode="true",
        opt_legacy_base_url="https://podcast-files.example.org",
    )
    with session_factory(engine)() as s:
        mod = ModuleConfigRepository(s).by_name("output", "archive")
        assert mod is not None
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert ver.options["feed_migration_mode"] is True
    assert ver.options["legacy_base_url"] == "https://podcast-files.example.org"

    edit = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    assert "https://podcast-files.example.org" in edit.text


def test_feed_migration_defaults_off(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    with session_factory(engine)() as s:
        mod = ModuleConfigRepository(s).by_name("output", "archive")
        assert mod is not None
        ver = ModuleConfigRepository(s).current_version(mod.id)
    assert ver.options["feed_migration_mode"] is False
    assert ver.options["legacy_base_url"] is None


def test_legacy_base_url_rejects_insecure(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    client, engine, _ = env
    _login(client, "root")
    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    token = _csrf(page.text)
    resp = client.post(
        "/admin/inputs-outputs/new",
        data=_archive_form(token, opt_legacy_base_url="http://insecure.example.org"),
        follow_redirects=False,
    )
    assert resp.status_code != 303 or b"https" in resp.content
    with session_factory(engine)() as s:
        assert ModuleConfigRepository(s).by_name("output", "archive") is None


def test_feed_migration_save_enqueues_rebuild(env: tuple[TestClient, Engine, GeorgConfig]) -> None:
    """Toggling feed migration mode on an enabled archive rewrites feed.xml via rebuild."""
    client, engine, _ = env
    _login(client, "root")
    _create_archive(client)
    mod = _module(engine)

    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(token, opt_feed_migration_mode="true"),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == REBUILD_OUTPUT]
    assert len(jobs) == 1
    assert jobs[0].payload["output"] == "archive"


def _seed_r2_toml_archive(engine: Engine) -> int:
    """Simulate a georg.toml-seeded R2 archive: env-referenced keys, no explicit region."""
    from georg.db.module_store import create_module_with_secrets

    with session_factory(engine).begin() as s:
        mod, _ = create_module_with_secrets(
            s,
            kind="output",
            name="archive",
            module_type="static_archive",
            options={
                "provider": "r2",
                "bucket": "sermons-r2-bucket",
                "endpoint_url": "https://abc123.r2.cloudflarestorage.com",
                "base_url": "https://sermons.example.org",
                "auth_mode": "access_key",
                "access_key_id": "env:GEORG_TEST_R2_AKID",
                "secret_access_key": "env:GEORG_TEST_R2_SECRET",
                "rendition": "sermon",
                "church_name": "Grace Church",
                "archive_title": "Sermon Archive",
                "accent": "#354f8c",
            },
            renditions=["sermon"],
            created_by=None,
        )
        return mod.id


def test_r2_toml_env_archive_edit_without_region_change(
    env: tuple[TestClient, Engine, GeorgConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 derives region=auto during validation; an untouched edit must not be
    misread as a host change when the TOML options omit region entirely."""
    monkeypatch.setenv("GEORG_TEST_R2_AKID", "akid")
    monkeypatch.setenv("GEORG_TEST_R2_SECRET", "r2secret")
    client, engine, _ = env
    mod_id = _seed_r2_toml_archive(engine)
    _login(client, "root")
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    assert page.status_code == 200
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/edit",
        data=_archive_form(
            token,
            opt_provider="r2",
            opt_region="",
            opt_endpoint_url="https://abc123.r2.cloudflarestorage.com",
            opt_auth_mode="access_key",
            opt_access_key_id="",
            opt_secret_access_key="",
            opt_church_name="Grace Church renamed",
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:2000]
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod_id)
        assert ver.options["access_key_id"] == "env:GEORG_TEST_R2_AKID"
        assert ver.options["church_name"] == "Grace Church renamed"


def test_r2_toml_env_archive_endpoint_change_refused(
    env: tuple[TestClient, Engine, GeorgConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEORG_TEST_R2_AKID", "akid")
    monkeypatch.setenv("GEORG_TEST_R2_SECRET", "r2secret")
    client, engine, _ = env
    mod_id = _seed_r2_toml_archive(engine)
    _login(client, "root")
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/edit",
        data=_archive_form(
            token,
            opt_provider="r2",
            opt_region="",
            opt_endpoint_url="https://evil.example.com",
            opt_auth_mode="access_key",
            opt_access_key_id="",
            opt_secret_access_key="",
        ),
    )
    assert resp.status_code == 400
    assert "never sent" in resp.text


def test_sermon_video_fields_uploads_and_toggle_enqueue_rebuild(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, _ = env
    _login(client, "root")
    form = client.get("/admin/inputs-outputs/new?kind=output&module_type=static_archive")
    for field in (
        "opt_include_sermon_video",
        "opt_video_mode",
        "opt_video_rendition",
        "opt_video_bitrate_kbps",
        "opt_video_width",
        "opt_video_height",
        "opt_draw_overlay_badges",
        "opt_transition_fade_ms",
        "asset_intro",
        "asset_outro",
    ):
        assert field in form.text
    assert "opt_intro_path" not in form.text
    assert "opt_outro_path" not in form.text

    _create_archive(client)
    queue = JobQueue(engine)
    for job in queue.list(status="queued"):
        assert queue.cancel(job.id)
    mod = _module(engine)
    page = client.get(f"/admin/inputs-outputs/{mod.id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod.id}/edit",
        data=_archive_form(
            token,
            opt_include_sermon_video="on",
            opt_video_mode="sermon_and_readings",
            opt_video_rendition="archive_video",
            opt_video_bitrate_kbps="1000",
            opt_video_width="1280",
            opt_video_height="720",
            opt_transition_fade_ms="1000",
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:2000]
    rebuilds = [
        job
        for job in queue.list(status="queued")
        if job.kind == REBUILD_OUTPUT and job.payload.get("output") == "archive"
    ]
    assert len(rebuilds) == 1
    with session_factory(engine)() as s:
        version = ModuleConfigRepository(s).current_version(mod.id)
    options = version.options
    assert options["include_sermon_video"] is True
    assert options["video_mode"] == "sermon_and_readings"
    assert options["video_rendition"] == "archive_video"
    assert options["video_bitrate_kbps"] == 1000
    assert options["intro_path"] == ""
    assert options["outro_path"] == ""
    from georg.pipeline.service import _parse_video_options

    parsed = _parse_video_options(
        OutputConfig(name="archive", type="static_archive", options=options), options
    )
    assert parsed is not None
    assert parsed.intro_path == ""
    assert parsed.outro_path == ""
