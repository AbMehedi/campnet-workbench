"""Processing-job lifecycle (plan M2-05a1, ADR 0006 §7).

``queued → running → succeeded | failed``, and ``running → queued`` for a retry. The rules live
in ``repositories/jobs.py`` as conditional UPDATEs; this module adds input checks, the stale
thresholds and job creation. Like every service it never commits: the caller does.

- ``start_job`` returns the job; its ``attempts`` is the caller's **fencing token**, passed to
  every later transition. A transition that returns ``None``/``False`` changed nothing (wrong
  state, or the attempt was taken over), and a job instance the session already held was **not**
  refreshed then: don't trust it.
- When ``heartbeat`` returns False inside a chunk transaction, the worker has lost the job and
  must raise, so the chunk rolls back (M2-05a2).

Not yet authorized (pre-M4), like the other M2 services. Sweeps are cross-project by design.
"""

import re
import uuid
from datetime import timedelta
from enum import StrEnum

from sqlalchemy.orm import Session

from app.core.logging import is_valid_request_id
from app.models import ImportBatch, JobType, ProcessingJob
from app.models.job import ERROR_CODE_PATTERN
from app.repositories import import_batches
from app.repositories import jobs as repo
from app.repositories._unique import add_if_unique
from app.services.errors import conflict

LOST_AFTER = timedelta(minutes=5)  # running, no heartbeat
UNSTARTED_AFTER = timedelta(minutes=10)  # queued, not started since last (re)queue or claim

_ERROR_CODE = re.compile(ERROR_CODE_PATTERN)  # the same pattern as the database CHECK


class JobErrorCode(StrEnum):
    """Job-level codes; import jobs also use ``FileErrorCode`` values."""

    WORKER_LOST = "WORKER_LOST"
    TRANSIENT_ERROR = "TRANSIENT_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    FILE_MISSING = "FILE_MISSING"
    JOB_TIMEOUT = "JOB_TIMEOUT"  # the queue's time limit; a retry would hit it again (M2-05a2)


def check_error_code(code: str) -> str:
    """A stable upper-case code, never exception text (rule 6)."""
    if not _ERROR_CODE.fullmatch(code):
        raise ValueError("error code must be an upper-case code")
    return code


def _check_count(value: int) -> int:
    if value < 0:
        raise ValueError("progress must not be negative")
    return value


def create_import_job(
    session: Session, batch: ImportBatch, *, request_id: str | None = None
) -> ProcessingJob:
    """A queued job for ``batch``. One job per batch; a finalized batch gets none.

    The caller owns the ordering against ``finalize_batch``: the import API creates the job in
    the transaction that creates the batch (M2-05b), before any worker can finalize it.
    """
    if not import_batches.is_open(session, batch.id):
        raise conflict("import batch", "already finalized")
    job = ProcessingJob(
        project_id=batch.project_id,
        job_type=JobType.IMPORT,
        import_batch_id=batch.id,
        request_id=request_id if is_valid_request_id(request_id) else None,
    )
    if not add_if_unique(session, job, "uq_processing_jobs_import_batch_id"):
        raise conflict("processing job")
    return job


def mark_enqueued(session: Session, job_id: uuid.UUID) -> bool:
    """Set ``enqueued_at`` after a delivery was queued (no-op unless the job is ``queued``)."""
    return repo.mark_enqueued(session, job_id)


def start_job(session: Session, job_id: uuid.UUID) -> ProcessingJob | None:
    """``queued → running``. None: another delivery already took it, or it isn't queued."""
    return repo.start(session, job_id)


def heartbeat(session: Session, job_id: uuid.UUID, attempt: int, progress_done: int) -> bool:
    return repo.heartbeat(session, job_id, attempt, _check_count(progress_done))


def set_progress_total(session: Session, job_id: uuid.UUID, attempt: int, total: int) -> bool:
    return repo.set_progress_total(session, job_id, attempt, _check_count(total))


def succeed(session: Session, job_id: uuid.UUID, attempt: int) -> ProcessingJob | None:
    return repo.succeed(session, job_id, attempt)


def fail(session: Session, job_id: uuid.UUID, attempt: int, code: str) -> ProcessingJob | None:
    return repo.fail(session, job_id, attempt, check_error_code(code))


def requeue_or_fail(
    session: Session, job_id: uuid.UUID, attempt: int, code: str
) -> ProcessingJob | None:
    """Back to ``queued`` while attempts are left, else ``failed``. The caller enqueues."""
    return repo.requeue_or_fail(session, job_id, attempt, check_error_code(code))


def recover_stale_jobs(session: Session) -> list[ProcessingJob]:
    """Requeue (or fail) lost jobs and claim unstarted ones; return the jobs to enqueue.

    The caller commits, then enqueues them. Jobs whose attempts ran out end ``failed`` with
    ``WORKER_LOST`` and are not returned.
    """
    lost = repo.requeue_lost(session, LOST_AFTER, JobErrorCode.WORKER_LOST)
    to_enqueue = {job.id: job for job in lost if job.status == "queued"}
    for job in repo.claim_unstarted(session, UNSTARTED_AFTER):
        to_enqueue.setdefault(job.id, job)
    return list(to_enqueue.values())
