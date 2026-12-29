# SPDX-License-Identifier: AGPL-3.0-only
"""The worker role: leases jobs from the queue and runs them."""

import logging
import os
import smtplib
import socket
import threading
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import Engine

from georg.core.config import GeorgConfig
from georg.core.settings import replace_config
from georg.db.engine import session_factory
from georg.db.module_store import load_effective_config_if_changed
from georg.db.repositories import ActivityRepository, ServiceRepository
from georg.idle import IdleWatchdog
from georg.jobs.queue import JobQueue, LeasedJob, LeaseLostError
from georg.notify import SmtpFactory, notify_job_failed, notify_review
from georg.pipeline.registry import Processors, build_processors
from georg.pipeline.retention import CLEANUP, cleanup, maybe_enqueue_cleanup
from georg.pipeline.service import (
    DISCOVER,
    IMPORT_LEGACY,
    PROCESS,
    PUBLISH,
    REBUILD_OUTPUT,
    RENDER,
    discover,
    import_legacy_sermons,
    process_service,
    publish_sermon,
    rebuild_output,
    render_revision,
)
from georg.pipeline.service_share import (
    PRIVATE_SERVICE_SHARE,
    record_private_service_share_failure,
    run_private_service_share,
)

log = logging.getLogger(__name__)

NOTIFY = "notify"

JOB_LABELS: dict[str, str] = {
    DISCOVER: "Check for new recordings",
    CLEANUP: "Retention cleanup",
    PROCESS: "Processing",
    NOTIFY: "Review notification",
    RENDER: "Audio rendering",
    PUBLISH: "Publishing",
    REBUILD_OUTPUT: "Archive rebuild",
    IMPORT_LEGACY: "Legacy sermon import",
    PRIVATE_SERVICE_SHARE: "Private service download link",
}


class _Heartbeat:
    """Extends a job's lease in the background while it runs."""

    def __init__(self, queue: JobQueue, job: LeasedJob) -> None:
        self._queue, self._job = queue, job
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        interval = self._queue.lease_duration.total_seconds() / 3
        while not self._stop.wait(interval):
            try:
                self._queue.heartbeat(self._job.id, self._job.worker_id)
            except LeaseLostError:
                log.warning("job %d: lease lost", self._job.id)
                return

    def __enter__(self) -> None:
        self._thread.start()

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()


class Worker:
    """Runs queued jobs: discover, process, notify, render and publish."""

    def __init__(
        self,
        config: GeorgConfig,
        engine: Engine,
        *,
        queue: JobQueue | None = None,
        processors: Processors | None = None,
        worker_id: str | None = None,
        watchdog: IdleWatchdog | None = None,
        watchdog_factory: Callable[[GeorgConfig], IdleWatchdog] | None = None,
        smtp_factory: SmtpFactory = smtplib.SMTP,
    ) -> None:
        self.config = config
        self._file_config = config.model_copy(deep=True)
        self.sessions = session_factory(engine)
        self._readers = session_factory(engine, immediate=False)
        self._modules_seeded = False
        self.queue = queue or JobQueue(engine)
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self._processors = processors
        self._processors_injected = processors is not None
        self.watchdog = watchdog
        self._watchdog_injected = watchdog is not None
        self._watchdog_factory = watchdog_factory
        self.smtp_factory = smtp_factory
        self._settings_fingerprint: str | None = None
        self.refresh_settings()

        self.handlers: dict[str, Callable[[dict[str, Any]], object]] = {
            REBUILD_OUTPUT: lambda payload: rebuild_output(
                self.config, self.sessions, str(payload["output"])
            ),
            IMPORT_LEGACY: lambda payload: import_legacy_sermons(
                self.config,
                self.sessions,
                str(payload["output"]),
                payload.get("items") or (),
            ),
            DISCOVER: self._discover,
            CLEANUP: lambda _: cleanup(self.config, self.sessions, self.queue),
            PROCESS: self._process,
            NOTIFY: lambda payload: notify_review(
                self.config, self.sessions, int(payload["service_id"]), factory=self.smtp_factory
            ),
            RENDER: lambda payload: render_revision(
                self.config, self.sessions, int(payload["revision_id"]), self.processors
            ),
            PRIVATE_SERVICE_SHARE: lambda payload: run_private_service_share(
                self.config, self.sessions, payload
            ),
            PUBLISH: lambda payload: publish_sermon(
                self.config,
                self.sessions,
                int(payload["sermon_id"]),
                only=payload.get("targets"),
                skip=payload.get("skip") or (),
                overwrite=payload.get("overwrite") or (),
                approver=payload.get("approver")
                if isinstance(payload.get("approver"), str)
                else None,
                expected_revision_id=payload.get("revision_id")
                if isinstance(payload.get("revision_id"), int)
                else None,
            ),
        }

    def refresh_settings(self) -> None:
        """Apply current DB overrides and module configs before building modules or jobs."""
        changed = load_effective_config_if_changed(
            self._file_config,
            self._readers,
            current_fingerprint=self._settings_fingerprint,
            seed=not self._modules_seeded,
        )
        self._modules_seeded = True
        if changed is None:
            return
        effective, current = changed
        first = self._settings_fingerprint is None
        replace_config(self.config, effective)
        self._settings_fingerprint = current
        if not first and not self._processors_injected:
            self._processors = None
        minutes = self.config.idle_shutdown_minutes
        if minutes is None and not self._watchdog_injected:
            self.watchdog = None
        elif self.watchdog is None and self._watchdog_factory is not None:
            self.watchdog = self._watchdog_factory(self.config)
        if self.watchdog is not None and minutes is not None:
            self.watchdog.idle_after = timedelta(minutes=minutes)
        if self.watchdog is not None:
            self.watchdog.before_shutdown = self._discover_before_shutdown

    def _discover(self, _: dict[str, Any]) -> list[int]:
        found = discover(self.config, self.sessions, self.queue)
        maybe_enqueue_cleanup(self.config, self.queue)
        return found

    def _discover_before_shutdown(self) -> bool:
        """Final discovery pass before the watchdog powers off; True if it queued work.

        Not `_discover`: queueing the daily cleanup job here would restart the idle
        period every time it runs, and cleanup can wait for the next time the host is up.
        """
        return bool(discover(self.config, self.sessions, self.queue))

    def _process(self, payload: dict[str, Any]) -> int | None:
        service_id = int(payload["service_id"])
        revision_id = process_service(
            self.config,
            self.sessions,
            service_id,
            self.processors,
            reprocess=bool(payload.get("reprocess", False)),
        )
        if revision_id is not None and self.config.review.notify:
            self.queue.enqueue(NOTIFY, {"service_id": service_id})
        return revision_id

    @property
    def processors(self) -> Processors:
        if self._processors is None:
            self._processors = build_processors(
                self.config.processors, calendar=self.config.calendar
            )
        return self._processors

    def _record(
        self,
        kind: str,
        message: str,
        *,
        level: str = "info",
        service_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Write one activity event; logging the activity must never stop a job."""
        try:
            with self.sessions.begin() as session:
                ActivityRepository(session).record(
                    kind, message, level=level, service_id=service_id, detail=detail
                )
        except Exception:
            log.exception("could not record activity event")

    def _service_label(self, service_id: int | None) -> str | None:
        if service_id is None:
            return None
        try:
            with self.sessions() as session:
                service = ServiceRepository(session).get(service_id)
            return service.title or service.source_ref
        except Exception:
            return None

    def _job_label(self, job: LeasedJob) -> str:
        label = JOB_LABELS.get(job.kind, job.kind)
        service_id = job.payload.get("service_id")
        if isinstance(service_id, int):
            title = self._service_label(service_id)
            if title:
                label += f" of {title}"
        return label

    def _record_success(self, job: LeasedJob, result: object) -> None:
        detail = {"job_id": job.id, **{k: v for k, v in job.payload.items() if k != "reprocess"}}
        service_id = job.payload.get("service_id")
        if job.kind == DISCOVER:
            found = result if isinstance(result, list) else []
            message = (
                f"Checked for new recordings; {len(found)} new"
                if found
                else "Checked for new recordings; nothing new"
            )
            self._record("discovery", message, detail={**detail, "found": len(found)})
        elif job.kind == NOTIFY and isinstance(service_id, int):
            self._record("review", "Review email sent", service_id=service_id, detail=detail)
        elif job.kind == CLEANUP:
            self._record("retention", "Retention cleanup finished", detail=detail)

    def run_once(self) -> bool:
        """Run the next due job; return False if there was none."""
        self.refresh_settings()
        job = self.queue.lease(self.worker_id, kinds=list(self.handlers))
        if job is None:
            return False
        log.info("job %d: %s %s (attempt %d)", job.id, job.kind, job.payload, job.attempts)
        result: object = None
        try:
            with _Heartbeat(self.queue, job):
                result = self.handlers[job.kind](job.payload)
        except Exception as exc:
            log.exception("job %d failed", job.id)
            try:
                status = self.queue.fail(job.id, self.worker_id, exc)
                log.info("job %d: now %s", job.id, status)
            except LeaseLostError:
                log.warning("job %d: lease lost before recording the failure", job.id)
                return True
            label = self._job_label(job)
            service_id = job.payload.get("service_id")
            detail = {"job_id": job.id, "attempts": job.attempts, **job.payload}
            if job.kind == PRIVATE_SERVICE_SHARE and status == "failed":
                created_by_id = job.payload.get("created_by_id")
                share_service_id = job.payload.get("service_id")
                if isinstance(share_service_id, int):
                    record_private_service_share_failure(
                        self.sessions,
                        share_service_id,
                        str(job.payload.get("created_at") or ""),
                        exc,
                        created_by_id if isinstance(created_by_id, int) else None,
                    )
            if status == "failed":
                self._record(
                    "jobs",
                    f"{label} failed: {exc}",
                    level="error",
                    service_id=service_id if isinstance(service_id, int) else None,
                    detail=detail,
                )
                self.notify_failures()
            else:
                self._record(
                    "jobs",
                    f"{label} failed; will try again: {exc}",
                    service_id=service_id if isinstance(service_id, int) else None,
                    detail=detail,
                )
            return True
        finally:
            if self._processors is not None:
                self._processors.release()
        try:
            self.queue.complete(job.id, self.worker_id)
        except LeaseLostError:
            log.warning("job %d: lease lost before completion; it will run again", job.id)
        else:
            self._record_success(job, result)
        return True

    def notify_failures(self) -> None:
        """Email reviewers about failed jobs not yet reported, once per job.

        Covers jobs failed by any worker, including leases that ran out of attempts.
        Without email settings, failures are still marked as reported, so turning email
        on later sends no backlog. Errors are logged; they never change a job's state
        or stop the worker.
        """
        try:
            jobs = self.queue.claim_failure_notices()
        except Exception:
            log.exception("cannot claim failed jobs for notification")
            return
        review = self.config.review
        if not review.notify or review.smtp is None:
            return
        for job in jobs:
            try:
                notify_job_failed(self.config, self.sessions, job, factory=self.smtp_factory)
                log.info("job %d: emailed reviewers about the failure", job.id)
            except Exception:
                log.exception("job %d: could not email reviewers about the failure", job.id)

    def run(self, *, poll_seconds: float = 30.0, stop: threading.Event | None = None) -> None:
        """Run jobs until `stop` is set, sleeping `poll_seconds` when idle.

        Between jobs the idle watchdog, if any, may shut the host down.
        """
        stop = stop or threading.Event()
        while not stop.is_set():
            self.refresh_settings()
            self.queue.reclaim_stale()
            self.notify_failures()
            if not self.run_once():
                if self.watchdog is not None:
                    self.watchdog.check()
                stop.wait(poll_seconds)
