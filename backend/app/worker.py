"""Background worker entry point (RQ). Run with: python -m app.worker [--queue default|health]

Long-running jobs (imports, media downloads, OCR, exports) are enqueued by the API and
executed here. Job modules live under app/processing/. Each worker process serves one queue:
the main worker serves ``default``; a small separate process serves ``health`` (plan 0004).
"""

import argparse
from collections.abc import Sequence
from typing import Any

from redis import Redis
from rq import Queue, SimpleWorker, Worker
from rq.job import Job

from app.core.config import Settings, load_settings_or_exit
from app.core.logging import configure_logging, is_valid_request_id, job_id_var, request_id_var
from app.processing.queues import DEFAULT_QUEUE, WORKER_QUEUE_CHOICES

# Idle workers refresh their registry key every WORKER_TTL - 15 s; the key expires
# WORKER_TTL + 60 s after the last refresh, so a dead worker disappears within ~2 min.
WORKER_TTL_S = 60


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


class CampnetWorker(CorrelatedJobMixin, Worker):
    pass


class CorrelatedSimpleWorker(CorrelatedJobMixin, SimpleWorker):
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
