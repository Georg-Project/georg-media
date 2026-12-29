# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the Inputs & Outputs web UI and module-backed everyday Settings rows."""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from georg.core.checks import CheckResult
from georg.core.config import GeorgConfig
from georg.core.secrets import SECRETS_KEY_ENV, generate_key
from georg.db.engine import session_factory
from georg.db.repositories import (
    AuditRepository,
    ModuleConfigRepository,
    SettingsRepository,
    UserRepository,
)
from georg.jobs.queue import JobQueue
from georg.storage.local import LocalStore
from georg.web import create_app
from georg.web.auth import hash_password

PASSWORD = "correct horse battery"


def _config(tmp_path: Path) -> GeorgConfig:
    return GeorgConfig.model_validate(
        {
            "instance": "test",
            "data_dir": tmp_path / "data",
            "inputs": [
                {
                    "name": "drive",
                    "type": "google_drive",
                    "options": {
                        "folder_id": "folder-123",
                        "credentials_file": "env:GEORG_TEST_CREDS",
                    },
                }
            ],
            "processors": {
                k: {"type": "unused"}
                for k in ("classifier", "detector", "transcriber", "formatter", "metadata")
            },
            "outputs": [
                {
                    "name": "website",
                    "type": "wordpress",
                    "renditions": ["sermon"],
                    "options": {
                        "base_url": "https://church.example",
                        "key_id": "2026-11",
                        "key": "env:GEORG_TEST_WP_KEY",
                    },
                },
                {
                    "name": "phone",
                    "type": "sftp",
                    "renditions": ["service_phone"],
                    "options": {
                        "host": "sftp.example",
                        "username": "georg",
                        "password": "env:GEORG_TEST_SFTP_PW",
                        "remote_path": "/srv/{date}.mp3",
                    },
                },
            ],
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
    env_key = generate_key()
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    monkeypatch.setenv("GEORG_TEST_WP_KEY", env_key)
    monkeypatch.setenv("GEORG_TEST_SFTP_PW", "sftp-env-secret")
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


def test_inputs_outputs_admin_only_and_linked_from_settings(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, _, _ = env
    _login(client, "view")
    assert client.get("/admin/inputs-outputs").status_code == 403
    settings_view = client.get("/admin/settings")
    assert settings_view.status_code == 200
    assert "/admin/inputs-outputs" not in settings_view.text

    _login(client, "root")
    settings_admin = client.get("/admin/settings")
    assert settings_admin.status_code == 200
    assert "/admin/inputs-outputs" in settings_admin.text
    # Only the three everyday website rows remain on Settings; other module rows are dropped.
    assert "outputs.website.options.content_prefix" in settings_admin.text
    assert "outputs.website.options.filename" in settings_admin.text
    assert "outputs.website.options.status" in settings_admin.text
    assert "inputs.drive.options.stable_minutes" not in settings_admin.text
    assert "outputs.website.transcript" not in settings_admin.text

    page = client.get("/admin/inputs-outputs")
    assert page.status_code == 200
    assert "drive" in page.text
    assert "website" in page.text
    assert "phone" in page.text


def test_file_drop_output_accepts_configured_video_rendition(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, cfg = env
    _login(client, "root")

    form_page = client.get("/admin/inputs-outputs/new?kind=output&module_type=youtube")
    token = _csrf(form_page.text)
    resp = client.post(
        "/admin/inputs-outputs/new",
        data={
            "csrf_token": token,
            "kind": "output",
            "module_type": "youtube",
            "name": "yt",
            "opt_client_id": "cid",
            "opt_client_secret": "client-secret",
            "opt_refresh_token": "refresh-token",
            "opt_video_mode": "sermon_only",
            "opt_video_rendition": "sermon_video",
            "opt_privacy_status": "unlisted",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    assert any(output.name == "yt" for output in cfg.outputs)

    form_page = client.get("/admin/inputs-outputs/new?kind=output&module_type=sftp")
    token = _csrf(form_page.text)
    resp = client.post(
        "/admin/inputs-outputs/new",
        data={
            "csrf_token": token,
            "kind": "output",
            "module_type": "sftp",
            "name": "video_drop",
            "opt_host": "sftp.example",
            "opt_port": "22",
            "opt_username": "georg",
            "opt_password": "sftp-secret",
            "opt_remote_path": "/srv/{date}.mp4",
            "opt_rendition": "sermon_video",
            "opt_timeout_s": "30",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    with session_factory(engine)() as session:
        mod = ModuleConfigRepository(session).by_name("output", "video_drop")
        assert mod is not None
        ver = ModuleConfigRepository(session).current_version(mod.id)
        assert set(ver.renditions) == set()
        assert ver.options["rendition"] == "sermon_video"

    form_page = client.get("/admin/inputs-outputs/new?kind=output&module_type=wordpress")
    token = _csrf(form_page.text)
    resp = client.post(
        "/admin/inputs-outputs/new",
        data={
            "csrf_token": token,
            "kind": "output",
            "module_type": "wordpress",
            "name": "bad_video_site",
            "opt_base_url": "https://church.example",
            "opt_key_id": "k1",
            "opt_key": "secret",
            "opt_rendition": "sermon_video",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 400
    assert "Unknown rendition" in resp.text
    assert "sermon_video" in resp.text

    with session_factory(engine)() as session:
        yt_mod = ModuleConfigRepository(session).by_name("output", "yt")
        assert yt_mod is not None
        yt_id = yt_mod.id
    page = client.get("/admin/inputs-outputs")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{yt_id}/toggle",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert client.get("/admin/settings").status_code == 200


def test_create_edit_preserve_secret_and_restore(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, cfg = env
    _login(client, "root")
    sessions = session_factory(engine)

    # Create a new WordPress output with a secret stored in Georg.
    form_page = client.get("/admin/inputs-outputs/new?kind=output&module_type=wordpress")
    assert form_page.status_code == 200
    token = _csrf(form_page.text)
    resp = client.post(
        "/admin/inputs-outputs/new",
        data={
            "csrf_token": token,
            "kind": "output",
            "module_type": "wordpress",
            "name": "staging",
            "renditions": ["sermon"],
            "transcript": "1",
            "opt_base_url": "https://staging.example",
            "opt_key_id": "k-staging",
            "opt_key": "super-secret-staging-key",
            "opt_status": "draft",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert any(o.name == "staging" for o in cfg.outputs)

    with sessions() as s:
        mod = ModuleConfigRepository(s).by_name("output", "staging")
        assert mod is not None
        mod_id = mod.id
        v1 = ModuleConfigRepository(s).current_version(mod_id)
        assert v1.number == 1
        assert v1.secrets_ciphertext is not None
        assert "super-secret-staging-key" not in str(v1.options)

    # Edit with blank secret -> preserves encrypted secret and bumps to v2.
    edit_page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    assert edit_page.status_code == 200
    assert "Saved in Georg" in edit_page.text
    assert "super-secret-staging-key" not in edit_page.text
    token = _csrf(edit_page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/edit",
        data={
            "csrf_token": token,
            "kind": "output",
            "module_type": "wordpress",
            "renditions": ["sermon"],
            "opt_base_url": "https://staging-v2.example",
            "opt_key_id": "k-staging",
            "opt_key": "",
            "opt_status": "publish",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    with sessions() as s:
        v2 = ModuleConfigRepository(s).current_version(mod_id)
        assert v2.number == 2
        assert v2.options["base_url"] == "https://staging-v2.example"
        assert v2.secrets_ciphertext is not None

    # History page lists v2 and v1; restoring v1 creates v3.
    hist = client.get(f"/admin/inputs-outputs/{mod_id}/history")
    assert hist.status_code == 200
    assert "https://staging-v2.example" in hist.text
    assert "https://staging.example" in hist.text
    assert "super-secret-staging-key" not in hist.text
    token = _csrf(hist.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/restore/{v1.id}",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with sessions() as s:
        v3 = ModuleConfigRepository(s).current_version(mod_id)
        assert v3.number == 3
        assert v3.source == "restore"
        assert v3.restored_from_version_id == v1.id
        assert v3.options["base_url"] == "https://staging.example"
        assert v3.secrets_ciphertext is not None
        actions = [e.action for e in AuditRepository(s).recent(20)]
        assert "module.create" in actions
        assert "module.update" in actions
        assert "module.restore" in actions


def test_unsaved_connection_test_redacts_typed_secret(
    env: tuple[TestClient, Engine, GeorgConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = env
    _login(client, "root")

    class FakeOutput:
        def __init__(self, key: str) -> None:
            self._key = key

        def check(self) -> CheckResult:
            return CheckResult(False, f"rejected key {self._key}")

    def fake_build_output(
        out_cfg: Any, *, timezone: str = "UTC", resolver: Any = None, data_dir: Any = None
    ) -> FakeOutput:
        resolved = resolver(out_cfg.options["key"])
        return FakeOutput(resolved)

    monkeypatch.setattr("georg.web.modules_admin.build_output", fake_build_output)

    form_page = client.get("/admin/inputs-outputs/new?kind=output&module_type=wordpress")
    token = _csrf(form_page.text)
    resp = client.post(
        "/admin/inputs-outputs/test",
        data={
            "csrf_token": token,
            "kind": "output",
            "module_type": "wordpress",
            "name": "probe",
            "opt_base_url": "https://probe.example",
            "opt_key_id": "k1",
            "opt_key": "brand-new-unsaved-secret",
            "opt_status": "draft",
        },
    )
    assert resp.status_code == 200
    assert "brand-new-unsaved-secret" not in resp.text
    assert "rejected key" in resp.text


def test_toggle_and_remove_preserve_history(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, cfg = env
    _login(client, "root")
    sessions = session_factory(engine)
    with sessions() as s:
        mod = ModuleConfigRepository(s).by_name("output", "phone")
        assert mod is not None
        mod_id = mod.id

    page = client.get("/admin/inputs-outputs")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/toggle",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert all(o.name != "phone" for o in cfg.outputs)

    page = client.get("/admin/inputs-outputs")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/remove",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with sessions() as s:
        repo = ModuleConfigRepository(s)
        assert repo.get(mod_id).deleted_at is not None
        assert len(repo.versions(mod_id)) >= 1


def test_settings_everyday_website_row_creates_module_version(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, cfg = env
    _login(client, "root")
    sessions = session_factory(engine)

    page = client.get("/admin/settings")
    token = _csrf(page.text)
    resp = client.post(
        "/admin/settings",
        data={
            "csrf_token": token,
            "key": "outputs.website.options.status",
            "value": "publish",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    website = next(o for o in cfg.outputs if o.name == "website")
    assert website.options["status"] == "publish"
    with sessions() as s:
        # Written to module_config_versions, NOT setting_overrides!
        assert "outputs.website.options.status" not in SettingsRepository(s).all()
        mod = ModuleConfigRepository(s).by_name("output", "website")
        assert mod is not None
        ver = ModuleConfigRepository(s).current_version(mod.id)
        assert ver.number == 2
        assert ver.source == "ui"
        assert ver.options["status"] == "publish"


# --- env:NAME hardening ---------------------------------------------------------


def _module_id(engine: Engine, kind: str, name: str) -> int:
    with session_factory(engine)() as s:
        mod = ModuleConfigRepository(s).by_name(kind, name)
        assert mod is not None
        return mod.id


def _wp_form(csrf: str, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "csrf_token": csrf,
        "kind": "output",
        "module_type": "wordpress",
        "name": "website",
        "renditions": ["sermon"],
        "opt_base_url": "https://church.example",
        "opt_key_id": "2026-11",
        "opt_key": "",
        "opt_status": "publish",
    }
    data.update(overrides)
    return data


@pytest.mark.parametrize(
    "typed", ["env:GEORG_TEST_WP_KEY", "ENV:GEORG_TEST_WP_KEY", " env:GEORG_TEST_WP_KEY "]
)
def test_env_secret_rejected_on_module_create(
    env: tuple[TestClient, Engine, GeorgConfig], typed: str
) -> None:
    client, engine, _ = env
    _login(client, "root")
    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=wordpress")
    token = _csrf(page.text)
    resp = client.post(
        "/admin/inputs-outputs/new",
        data=_wp_form(token, name="staging", opt_key=typed),
    )
    assert resp.status_code == 400
    assert "georg.toml" in resp.text
    with session_factory(engine)() as s:
        assert ModuleConfigRepository(s).by_name("output", "staging") is None


@pytest.mark.parametrize("typed", ["env:X", "ENV:X", " env:X "])
def test_env_secret_rejected_on_module_edit(
    env: tuple[TestClient, Engine, GeorgConfig], typed: str
) -> None:
    client, engine, _ = env
    _login(client, "root")
    mod_id = _module_id(engine, "output", "website")
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/edit",
        data=_wp_form(token, opt_key=typed),
    )
    assert resp.status_code == 400
    assert "georg.toml" in resp.text
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod_id)
        assert ver.options["key"] == "env:GEORG_TEST_WP_KEY"


@pytest.mark.parametrize("typed", ["env:X", "ENV:X", " env:X "])
def test_env_secret_rejected_on_module_test(
    env: tuple[TestClient, Engine, GeorgConfig], typed: str
) -> None:
    client, engine, _ = env
    _login(client, "root")
    mod_id = _module_id(engine, "output", "website")
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/test",
        data=_wp_form(token, opt_key=typed),
    )
    assert resp.status_code == 200
    assert "georg.toml" in resp.text

    page = client.get("/admin/inputs-outputs/new?kind=output&module_type=wordpress")
    token = _csrf(page.text)
    resp = client.post(
        "/admin/inputs-outputs/test",
        data=_wp_form(token, name="probe", opt_key=typed),
    )
    assert resp.status_code == 200
    assert "georg.toml" in resp.text


def test_toml_env_secret_preserved_on_blank_edit(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    """A georg.toml-seeded env:NAME reference survives a blank-input edit with an
    unchanged target host."""
    client, engine, _ = env
    _login(client, "root")
    mod_id = _module_id(engine, "output", "website")
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    assert "env:GEORG_TEST_WP_KEY" in page.text  # read-only status badge
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/edit",
        data=_wp_form(token, opt_key_id="2027-01"),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod_id)
        assert ver.options["key"] == "env:GEORG_TEST_WP_KEY"
        assert ver.options["key_id"] == "2027-01"


def test_toml_env_secret_host_change_refused_on_save(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, _ = env
    _login(client, "root")
    mod_id = _module_id(engine, "output", "website")
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/edit",
        data=_wp_form(token, opt_base_url="https://evil.example"),
    )
    assert resp.status_code == 400
    assert "never sent" in resp.text
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod_id)
        assert ver.options["base_url"] == "https://church.example"


def test_toml_env_secret_host_change_refused_on_test(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, _ = env
    _login(client, "root")
    mod_id = _module_id(engine, "output", "website")
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    token = _csrf(page.text)
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/test",
        data=_wp_form(token, opt_base_url="https://evil.example"),
    )
    assert resp.status_code == 200
    assert "never sent" in resp.text


def test_toml_env_secret_replaced_by_literal_on_host_change(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, _ = env
    _login(client, "root")
    mod_id = _module_id(engine, "output", "website")
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    token = _csrf(page.text)
    literal = "A" * 43 + "="
    resp = client.post(
        f"/admin/inputs-outputs/{mod_id}/edit",
        data=_wp_form(token, opt_base_url="https://evil.example", opt_key=literal),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod_id)
        assert ver.options["base_url"] == "https://evil.example"
        assert ver.options["key"] != "env:GEORG_TEST_WP_KEY"
        assert ver.secrets_ciphertext is not None


def test_sftp_env_secret_host_change_refused(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    client, engine, _ = env
    _login(client, "root")
    mod_id = _module_id(engine, "output", "phone")
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    token = _csrf(page.text)
    base = {
        "csrf_token": token,
        "kind": "output",
        "module_type": "sftp",
        "renditions": ["service_phone"],
        "opt_host": "evil.example",
        "opt_username": "georg",
        "opt_password": "",
        "opt_remote_path": "/srv/{date}.mp3",
    }
    resp = client.post(f"/admin/inputs-outputs/{mod_id}/edit", data=base)
    assert resp.status_code == 400
    assert "never sent" in resp.text
    resp = client.post(f"/admin/inputs-outputs/{mod_id}/test", data=base)
    assert resp.status_code == 200
    assert "never sent" in resp.text
    # unchanged host keeps working with a blank secret input
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    token = _csrf(page.text)
    base["csrf_token"] = token
    base["opt_host"] = "sftp.example"
    resp = client.post(f"/admin/inputs-outputs/{mod_id}/edit", data=base, follow_redirects=False)
    assert resp.status_code == 303
    with session_factory(engine)() as s:
        ver = ModuleConfigRepository(s).current_version(mod_id)
        assert ver.options["password"] == "env:GEORG_TEST_SFTP_PW"


def test_sftp_env_secret_port_change_refused(
    env: tuple[TestClient, Engine, GeorgConfig],
) -> None:
    """A different SSH service on another port must not receive the stored password."""
    client, engine, _ = env
    _login(client, "root")
    mod_id = _module_id(engine, "output", "phone")
    page = client.get(f"/admin/inputs-outputs/{mod_id}/edit")
    token = _csrf(page.text)
    base = {
        "csrf_token": token,
        "kind": "output",
        "module_type": "sftp",
        "renditions": ["service_phone"],
        "opt_host": "sftp.example",
        "opt_port": "2222",
        "opt_username": "georg",
        "opt_password": "",
        "opt_remote_path": "/srv/{date}.mp3",
    }
    resp = client.post(f"/admin/inputs-outputs/{mod_id}/edit", data=base)
    assert resp.status_code == 400
    assert "never sent" in resp.text
    resp = client.post(f"/admin/inputs-outputs/{mod_id}/test", data=base)
    assert resp.status_code == 200
    assert "never sent" in resp.text
