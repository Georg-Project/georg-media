# SPDX-License-Identifier: AGPL-3.0-only
"""Lightweight output rebuild job (ADR 0006 §7): the worker invokes the additive
`rebuild()` capability without touching sermon audio or local pipeline state."""

from pathlib import Path

import pytest
from sqlalchemy import Engine

from georg.core.config import GeorgConfig
from georg.jobs.queue import JobQueue
from georg.pipeline.service import REBUILD_OUTPUT
from georg.pipeline.worker import Worker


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
            "outputs": [
                {
                    "name": "archive",
                    "type": "static_archive",
                    "renditions": ["sermon"],
                    "options": {
                        "bucket": "b",
                        "base_url": "https://sermons.example.org",
                        "church_name": "Grace",
                        "archive_title": "Sermons",
                        "accent": "#354f8c",
                    },
                }
            ],
        }
    )


def test_rebuild_job_invokes_capability(
    tmp_path: Path, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    calls: list[str] = []

    class FakeOutput:
        name = "archive"

        def rebuild(self) -> None:
            calls.append("archive")

    monkeypatch.setattr("georg.pipeline.service.build_output", lambda *a, **k: FakeOutput())
    queue = JobQueue(engine)
    queue.enqueue(REBUILD_OUTPUT, {"output": "archive"})
    worker = Worker(config, engine, queue=queue)
    assert worker.run_once() is True
    assert calls == ["archive"]
    assert queue.counts().get("queued", 0) == 0


def test_rebuild_job_unknown_output_fails(
    tmp_path: Path, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    monkeypatch.setattr("georg.pipeline.service.build_output", lambda *a, **k: object())
    queue = JobQueue(engine)
    queue.enqueue(REBUILD_OUTPUT, {"output": "archive"})
    worker = Worker(config, engine, queue=queue)
    assert worker.run_once() is True
    # An output without the additive capability fails the job.
    statuses = [j.status for j in queue.list()]
    assert statuses and statuses[0] in ("queued", "failed")


def test_output_assets_survive_retention_cleanup(tmp_path: Path, engine: Engine) -> None:
    """Branding assets are configuration data, not service artifacts: retention
    cleanup never deletes `output-assets/` (ADR 0006 §7)."""
    from georg.core.assets import store_asset
    from georg.pipeline.retention import cleanup

    config = GeorgConfig.model_validate(
        {
            "instance": "test",
            "data_dir": tmp_path / "data",
            "retention": {"days": 1},
            "inputs": [],
            "processors": {
                k: {"type": "unused"}
                for k in ("classifier", "detector", "transcriber", "formatter", "metadata")
            },
        }
    )
    ref = store_asset(config.data_dir, b"\x89PNG\r\n\x1a\nplaceholder", "png")
    digest = ref.split(":")[1]
    asset_path = config.data_dir / "output-assets" / f"{digest}.png"
    assert asset_path.is_file()
    from georg.db.engine import session_factory

    cleanup(config, session_factory(engine), JobQueue(engine))
    assert asset_path.is_file()


def test_rebuild_refused_when_frozen(tmp_path: Path, engine: Engine) -> None:
    """After export the instance is frozen: rebuild jobs must not rewrite the archive."""
    from georg.core.errors import ModuleError
    from georg.db.engine import session_factory
    from georg.db.repositories import IdentityRepository
    from georg.pipeline.service import rebuild_output

    config = _config(tmp_path)
    sessions = session_factory(engine)
    with sessions.begin() as s:
        IdentityRepository(s).set_state("frozen")
    with pytest.raises(ModuleError, match="frozen"):
        rebuild_output(config, sessions, "archive")
