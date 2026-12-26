# SPDX-License-Identifier: AGPL-3.0-only
"""AGPL-3.0 section 13: the running source tarball is served without authentication."""

import io
import tarfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from georg import __version__
from georg.core.config import GeorgConfig
from georg.web import create_app

SECRET = "test-secret"


def _config(tmp_path: Path) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path / "data",
        "inputs": [{"name": "drive", "type": "local_folder", "options": {"root": tmp_path}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "wordpress_auth": {
            "enabled": True,
            "site_url": "https://www.example.org",
            "key_id": "test-key",
            "key": "dGVzdA",
            "allow_insecure_http": True,
        },
    })  # fmt: skip


def _build_tarball(path: Path) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for name, content in (
            ("LICENSE", "GNU AFFERO GENERAL PUBLIC LICENSE"),
            ("pyproject.toml", "[project]"),
            ("src/georg/__init__.py", "# SPDX-License-Identifier: AGPL-3.0-only\n"),
        ):
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


@pytest.fixture
def tarball(tmp_path: Path) -> Path:
    path = tmp_path / "source.tar.gz"
    _build_tarball(path)
    return path


@pytest.fixture
def client(engine: Engine, tmp_path: Path, tarball: Path) -> Iterator[TestClient]:
    app = create_app(_config(tmp_path), engine, secret_key=SECRET, source_tarball=tarball)
    with TestClient(app) as test_client:
        yield test_client


def test_source_tarball_served_unauthenticated_with_auth_enabled(client: TestClient) -> None:
    response = client.get("/source.tar.gz", follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/gzip"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment")
    assert f'filename="georg-media-{__version__}-source.tar.gz"' in disposition
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as tar:
        names = tar.getnames()
    assert "LICENSE" in names
    assert "pyproject.toml" in names
    assert any(name.startswith("src/") for name in names)


def test_source_tarball_does_not_redirect_to_login(client: TestClient) -> None:
    response = client.get("/source.tar.gz", follow_redirects=False)
    assert response.status_code != 303
    assert "login" not in response.headers.get("location", "")


def test_missing_tarball_returns_404(engine: Engine, tmp_path: Path) -> None:
    app = create_app(
        _config(tmp_path),
        engine,
        secret_key=SECRET,
        source_tarball=tmp_path / "does-not-exist.tar.gz",
    )
    with TestClient(app) as test_client:
        response = test_client.get("/source.tar.gz", follow_redirects=False)
    assert response.status_code == 404
    assert "not available" in response.text
    assert str(tmp_path) not in response.text


def test_footer_links_source_code_to_tarball(client: TestClient) -> None:
    response = client.get("/login")
    assert response.status_code == 200
    assert '<a href="/source.tar.gz">Source code</a>' in response.text
