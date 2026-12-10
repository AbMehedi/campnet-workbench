"""Background worker entry point (RQ). Run with: python -m app.worker [--queue default|health]

Long-running jobs (imports, media downloads, OCR, exports) are enqueued by the API and
executed here. Job modules live under app/processing/. Each worker process serves one queue:
the main worker serves ``default``; a small separate process serves ``health`` (plan 0004).
"""

import argparse
import logging
from collections.abc import Sequence
from typing import Any

from redis import Redis
from rq import Queue, SimpleWorker, Worker
from rq.defaults import DEFAULT_MAINTENANCE_TASK_INTERVAL
from rq.job import Job

from app.core.config import Settings, load_settings_or_exit
from app.core.logging import configure_logging, is_valid_request_id, job_id_var, request_id_var
from app.processing.jobs import sweep_stale_jobs
from app.processing.queues import DEFAULT_QUEUE, WORKER_QUEUE_CHOICES

logger = logging.getLogger(__name__)

# Idle workers refresh their registry key every WORKER_TTL - 15 s; the key expires
# WORKER_TTL + 60 s after the last refresh, so a dead worker disappears within ~2 min.
WORKER_TTL_S = 60
# The default worker sweeps stale processing jobs this often (plan M2-05a2). RQ checks between
# dequeues, so an idle worker sweeps about every 90 s (two 45 s dequeue timeouts).
SWEEP_INTERVAL_S = 60


class CorrelatedJobMixin:
    """Stamp job_id and the originating request_id on every log line written during a job.

    ``execute_job`` runs in the parent process around the forked work horse (``Worker``) or
    inline (``SimpleWorker``); the horse inherits the context, so RQ's own lines (Job OK, horse
    killed, timeout) carry the IDs too.
    """

    def execute_job(self, job: Job, queue: Queue) -> Any:
        request_id = job.meta.get("request_id")
        job_token = job_id_var.set(job.id)
        request_token = request_id_var.set(request_id if is_valid_request_id(request_id) else None)
        try:
            return super().execute_job(job, queue)  # type: ignore[misc]
        finally:
            request_id_var.reset(request_token)
            job_id_var.reset(job_token)


class StaleJobSweepMixin:
    """On a worker serving ``default``, RQ's maintenance also sweeps stale processing jobs.

    RQ runs maintenance on the first loop iteration (so this is also the startup sweep) and then
    every ``maintenance_interval`` seconds. A failing sweep is logged and never stops the worker.
    The ``health`` worker never sweeps: it stays free of the database (plan 0004).
    """

    def run_maintenance_tasks(self) -> None:
        super().run_maintenance_tasks()  # type: ignore[misc]
        if not any(queue.name == DEFAULT_QUEUE for queue in self.queues):  # type: ignore[attr-defined]
            return
        try:
            sweep_stale_jobs(self.connection)  # type: ignore[attr-defined]
        except Exception as exc:
            logger.warning("stale-job sweep failed", extra={"exc_type": type(exc).__name__})


class CampnetWorker(CorrelatedJobMixin, StaleJobSweepMixin, Worker):
    pass


class CorrelatedSimpleWorker(CorrelatedJobMixin, StaleJobSweepMixin, SimpleWorker):
    """Non-forking variant (tests)."""


def configure_worker_logging(settings: Settings) -> None:
    include_traceback = settings.app_env == "development"  # ADR 0003
    configure_logging(
        "worker",
        settings.log_level,
        include_traceback=include_traceback,
        # RQ puts formatted tracebacks (with exception text) into messages on rq.* loggers.
        first_line_only=() if include_traceback else ("rq",),
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m app.worker")
    parser.add_argument("--queue", choices=WORKER_QUEUE_CHOICES, default=DEFAULT_QUEUE)
    return parser.parse_args(argv)


def build_worker(queue_name: str, connection: Redis) -> CampnetWorker:
    return CampnetWorker(
        [Queue(queue_name, connection=connection)],
        connection=connection,
        worker_ttl=WORKER_TTL_S,
        maintenance_interval=(
            SWEEP_INTERVAL_S if queue_name == DEFAULT_QUEUE else DEFAULT_MAINTENANCE_TASK_INTERVAL
        ),
        # Job descriptions include the repr of job arguments.
        log_job_description=False,
    )


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    settings = load_settings_or_exit()  # refuse to start on insecure config (ADR 0004)
    configure_worker_logging(settings)
    connection = Redis.from_url(settings.redis_url)
    build_worker(args.queue, connection).work(logging_level=settings.log_level)


if __name__ == "__main__":
    main()
