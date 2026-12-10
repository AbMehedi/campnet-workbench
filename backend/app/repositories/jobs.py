"""Conditional transitions of ``processing_jobs`` (plan M2-05a1).

Every transition is one ``UPDATE … WHERE <expected state> RETURNING``: no read-modify-write, so
two deliveries, a sweep and a slow worker can never both win. After ``start``, the job's
``attempts`` is the worker's fencing token: its later transitions match ``attempts = :attempt``
too, so a worker whose job was requeued and restarted can't change it any more.

Times are SQL ``clock_timestamp()`` (statement time), not ``now()`` (transaction start): a
heartbeat written at the end of a long transaction must not look old. ``updated_at`` comes from
the model's ``onupdate``.
"""

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import (
    ColumnElement,
    Interval,
    Select,
    Update,
    case,
    func,
    literal,
    null,
    select,
    update,
)
from sqlalchemy.orm import InstrumentedAttribute, Session

from app.models import JobStatus, ProcessingJob

_NOW = func.clock_timestamp()
_CAN_RETRY = ProcessingJob.attempts < ProcessingJob.max_attempts


def _older_than(
    column: ColumnElement[datetime] | InstrumentedAttribute[datetime | None], age: timedelta
) -> ColumnElement[bool]:
    return column < _NOW - literal(age, Interval())


def _one(session: Session, stmt: Update) -> ProcessingJob | None:
    returning = stmt.returning(ProcessingJob).execution_options(populate_existing=True)
    return session.execute(returning).scalar_one_or_none()


def _many(session: Session, stmt: Update) -> Sequence[ProcessingJob]:
    returning = stmt.returning(ProcessingJob).execution_options(populate_existing=True)
    return session.execute(returning).scalars().all()


def _touched(session: Session, stmt: Update) -> bool:
    """For per-chunk updates: no entity refresh, just whether a row matched."""
    returning = stmt.returning(ProcessingJob.id).execution_options(synchronize_session=False)
    return session.execute(returning).first() is not None


def _owned(job_id: uuid.UUID, attempt: int) -> Update:
    """The running job, still on this worker's attempt."""
    return update(ProcessingJob).where(
        ProcessingJob.id == job_id,
        ProcessingJob.status == JobStatus.RUNNING,
        ProcessingJob.attempts == attempt,
    )


def _requeue_or_fail_values(code: str) -> dict[str, object]:
    return {
        "status": case((_CAN_RETRY, JobStatus.QUEUED.value), else_=JobStatus.FAILED.value),
        "enqueued_at": case((_CAN_RETRY, _NOW), else_=ProcessingJob.enqueued_at),
        "finished_at": case((_CAN_RETRY, null()), else_=_NOW),
        "error_code": code,
    }


def start(session: Session, job_id: uuid.UUID) -> ProcessingJob | None:
    """``queued → running``; the returned ``attempts`` is the new fencing token."""
    stmt = (
        update(ProcessingJob)
        .where(ProcessingJob.id == job_id, ProcessingJob.status == JobStatus.QUEUED)
        .values(
            status=JobStatus.RUNNING,
            attempts=ProcessingJob.attempts + 1,
            started_at=_NOW,
            heartbeat_at=_NOW,
            progress_done=0,
            error_code=None,
        )
    )
    return _one(session, stmt)


def heartbeat(session: Session, job_id: uuid.UUID, attempt: int, progress_done: int) -> bool:
    stmt = _owned(job_id, attempt).values(heartbeat_at=_NOW, progress_done=progress_done)
    return _touched(session, stmt)


def set_progress_total(session: Session, job_id: uuid.UUID, attempt: int, total: int) -> bool:
    stmt = _owned(job_id, attempt).values(heartbeat_at=_NOW, progress_total=total)
    return _touched(session, stmt)


def succeed(session: Session, job_id: uuid.UUID, attempt: int) -> ProcessingJob | None:
    stmt = _owned(job_id, attempt).values(
        status=JobStatus.SUCCEEDED, finished_at=_NOW, error_code=None
    )
    return _one(session, stmt)


def fail(session: Session, job_id: uuid.UUID, attempt: int, code: str) -> ProcessingJob | None:
    stmt = _owned(job_id, attempt).values(
        status=JobStatus.FAILED, finished_at=_NOW, error_code=code
    )
    return _one(session, stmt)


def requeue_or_fail(
    session: Session, job_id: uuid.UUID, attempt: int, code: str
) -> ProcessingJob | None:
    """Back to ``queued`` while attempts are left, else ``failed``; both keep ``code``."""
    return _one(session, _owned(job_id, attempt).values(**_requeue_or_fail_values(code)))


def mark_enqueued(session: Session, job_id: uuid.UUID) -> bool:
    """Record that a delivery was put on the queue; a no-op once a worker has started it."""
    stmt = (
        update(ProcessingJob)
        .where(ProcessingJob.id == job_id, ProcessingJob.status == JobStatus.QUEUED)
        .values(enqueued_at=_NOW)
    )
    return _touched(session, stmt)


def _sweepable(*conditions: ColumnElement[bool]) -> Select[uuid.UUID]:
    """Ids matching ``conditions``, locked in id order; rows another session holds are skipped.

    Ordered locking keeps overlapping sweeps from deadlocking, and SKIP LOCKED means a job whose
    worker is writing a heartbeat right now (or that another sweeper holds) is left alone.
    """
    return (
        select(ProcessingJob.id)
        .where(*conditions)
        .order_by(ProcessingJob.id)
        .with_for_update(skip_locked=True)
    )


def requeue_lost(session: Session, stale_after: timedelta, code: str) -> Sequence[ProcessingJob]:
    """Every running job without a heartbeat for ``stale_after``: requeued or failed.

    No fencing token: the stale heartbeat is the condition. A worker that is still alive finds
    its attempt gone at its next transition.
    """
    conditions = (
        ProcessingJob.status == JobStatus.RUNNING,
        _older_than(ProcessingJob.heartbeat_at, stale_after),
    )
    stmt = (
        update(ProcessingJob)
        .where(ProcessingJob.id.in_(_sweepable(*conditions)), *conditions)
        .values(**_requeue_or_fail_values(code))
    )
    return _many(session, stmt)


def claim_unstarted(session: Session, stale_after: timedelta) -> Sequence[ProcessingJob]:
    """Queued jobs not started ``stale_after`` after their last (re)queue or claim.

    A claim, not a read: it moves ``enqueued_at``, so two sweepers never return the same job.
    """
    conditions = (
        ProcessingJob.status == JobStatus.QUEUED,
        _older_than(
            func.coalesce(ProcessingJob.enqueued_at, ProcessingJob.created_at), stale_after
        ),
    )
    stmt = (
        update(ProcessingJob)
        .where(ProcessingJob.id.in_(_sweepable(*conditions)), *conditions)
        .values(enqueued_at=_NOW)
    )
    return _many(session, stmt)
