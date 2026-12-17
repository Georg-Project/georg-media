# SPDX-License-Identifier: AGPL-3.0-only
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine

from georg.core.config import GeorgConfig
from georg.db.engine import session_factory
from georg.db.repositories import SettingsRepository, UserRepository
from georg.db.types import utcnow
from georg.jobs.queue import JobQueue
from georg.pipeline.worker import Worker


def _config(tmp_path: Path) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path,
        "inputs": [{"name": "local", "type": "local_folder", "options": {"root": tmp_path}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "review": {"notify": []},
    })  # fmt: skip


def test_worker_reloads_effective_config_before_jobs(engine: Engine, tmp_path: Path) -> None:
    config = _config(tmp_path)
    assert config.review.notify == ()
    worker = Worker(config, engine, worker_id="w")
    assert worker.config.review.notify == ()

    with session_factory(engine).begin() as session:
        user = UserRepository(session).add("root", "hash", "admin")
        SettingsRepository(session).set("review.notify", ["reviewer@example.org"], user.id)
        SettingsRepository(session).set("retention.days", 21, user.id)

    worker.refresh_settings()
    assert worker.config.review.notify == ("reviewer@example.org",)
    assert worker.config.retention.days == 21

    with session_factory(engine).begin() as session:
        SettingsRepository(session).delete("retention.days")
    worker.refresh_settings()
    assert worker.config.retention.days == 60


def test_worker_uses_overrides_from_the_next_job(engine: Engine, tmp_path: Path) -> None:
    config = _config(tmp_path)
    queue = JobQueue(engine)
    worker = Worker(config, engine, queue=queue, worker_id="w")
    seen: list[tuple[str, ...]] = []
    worker.handlers["probe"] = lambda _: seen.append(worker.config.review.notify)

    queue.enqueue("probe", {}, run_after=utcnow() - timedelta(seconds=5))
    assert worker.run_once()
    assert seen == [()]

    with session_factory(engine).begin() as session:
        user = UserRepository(session).add("root", "hash", "admin")
        SettingsRepository(session).set("review.notify", ["reviewer@example.org"], user.id)
    queue.enqueue("probe", {}, run_after=utcnow() - timedelta(seconds=5))
    assert worker.run_once()
    assert seen == [(), ("reviewer@example.org",)]


def test_publish_job_passes_the_approver(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(_config(tmp_path), engine, worker_id="w")
    calls: list[dict[str, Any]] = []

    def fake_publish(*args: Any, **kwargs: Any) -> dict[str, str]:
        calls.append(kwargs)
        return {}

    monkeypatch.setattr("georg.pipeline.worker.publish_sermon", fake_publish)
    worker.handlers["publish"]({"sermon_id": 3, "revision_id": 8, "approver": "Jane Reviewer"})
    assert calls[0]["approver"] == "Jane Reviewer"
    assert calls[0]["expected_revision_id"] == 8
    calls.clear()
    worker.handlers["publish"]({"sermon_id": 3})
    assert calls[0]["approver"] is None
    assert calls[0]["expected_revision_id"] is None
