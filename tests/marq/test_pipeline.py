# SPDX-License-Identifier: AGPL-3.0-only
"""Pipeline-facing Marq bulletin retrieval tests, fully offline."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest
from sqlalchemy import Engine

from georg.core.secrets import SECRETS_KEY_ENV, generate_key
from georg.core.types import SourceItem, SourcePart
from georg.db.engine import session_factory
from georg.db.marq_store import MarqRepository, MarqSettings
from georg.marq.client import MarqApiError
from georg.pipeline import service as pipeline


def _item() -> SourceItem:
    return SourceItem(
        source_type="test",
        source_ref="service-1",
        title="Morning Worship",
        service_date=date(2026, 1, 4),
        parts=(SourcePart(ref="part-1", name="part.mp3"),),
    )


def _configure(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    with session_factory(engine).begin() as session:
        MarqRepository(session).save(
            MarqSettings(
                enabled=True,
                client_id="client-1",
                client_secret="secret-1",
                access_token="access-1",
                refresh_token="refresh-1",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )


class FakeMarqClient:
    projects: ClassVar[list[dict[str, Any]]] = []
    error: ClassVar[Exception | None] = None

    def __init__(self, **_kwargs: Any) -> None:
        pass

    def __enter__(self) -> "FakeMarqClient":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def list_projects(self, *, parent: str | None = None) -> list[dict[str, Any]]:
        if self.error is not None:
            raise self.error
        return self.projects

    def export_pdf(self, project_id: str, dest: Path, *, dpi: str = "150") -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.4\n")
        return dest


def test_fetch_marq_bulletin_best_effort(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(engine, monkeypatch)
    FakeMarqClient.projects = [
        {"id": "p1", "title": "January 4, 2026 Bulletin", "lastModified": "2026-01-03T00:00:00Z"}
    ]
    FakeMarqClient.error = None
    monkeypatch.setattr(pipeline, "MarqClient", FakeMarqClient)
    found = pipeline._fetch_marq_bulletin(session_factory(engine), _item(), tmp_path)
    assert found == tmp_path / "marq-bulletin.pdf"
    assert found is not None
    assert found.read_bytes().startswith(b"%PDF")


def test_fetch_marq_bulletin_no_match_skips(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _configure(engine, monkeypatch)
    FakeMarqClient.projects = [{"id": "p1", "title": "Epiphany Bulletin"}]
    FakeMarqClient.error = None
    monkeypatch.setattr(pipeline, "MarqClient", FakeMarqClient)
    assert pipeline._fetch_marq_bulletin(session_factory(engine), _item(), tmp_path) is None
    assert "no Marq bulletin project matches" in caplog.text


def test_fetch_marq_bulletin_api_error_does_not_fail_audio_processing(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _configure(engine, monkeypatch)
    FakeMarqClient.projects = []
    FakeMarqClient.error = MarqApiError("Marq API request failed with HTTP 500")
    monkeypatch.setattr(pipeline, "MarqClient", FakeMarqClient)
    assert pipeline._fetch_marq_bulletin(session_factory(engine), _item(), tmp_path) is None
    assert "Marq bulletin unavailable" in caplog.text
