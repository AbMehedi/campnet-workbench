"""Processing jobs on the RQ queue: enqueue, run, recover (plan M2-05a2).

The database is the authority (``processing_jobs``, plan M2-05a1); RQ only delivers. A delivery
starts the job with a guarded transition, so duplicate deliveries do nothing, and the attempt
number fences every later write. ``enqueue_job`` lives here, not in ``services``, because it
names the job function.

Failures (``classify``): permanent ones end the job ``failed`` with a code; transient ones
requeue it (and enqueue it again at once, best effort) until its attempts run out. The job
function then raises ``JobFailedError(code)`` ``from None``, so RQ's failed registry in Redis
holds the code only, not the original exception's text (plan D6). Logs carry ids, codes and
exception type names, never ``str(exc)`` (ADR 0003; development adds tracebacks in the log).
"""

import logging
import uuid
from dataclasses import dataclass
from enum import StrEnum

from redis import Redis
from rq import Queue, get_current_job
from rq.job import Job
from rq.timeouts import JobTimeoutException
from sqlalchemy import exc as sa_exc
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import get_engine, get_sessionmaker
from app.ingestion.issues import ImportFileError
from app.models import JobStatus, JobType, ProcessingJob
from app.processing import import_job
from app.processing.errors import JobFailedError, JobLostError
from app.processing.queues import DEFAULT_QUEUE, enqueue
from app.services import jobs
from app.services.jobs import JobErrorCode
from app.storage import (
    InvalidStorageKeyError,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    ObjectTooLargeError,
    StorageError,
    StorageNotConfiguredError,
    get_storage,
)

logger = logging.getLogger(__name__)

IMPORT_JOB_TIMEOUT_S = 3600  # 100 000 records, the parser's cap
FAILURE_TTL_S = 3600  # RQ keeps a failed delivery (code only) this long
_TRANSIENT_DB_ERRORS = (sa_exc.OperationalError, sa_exc.InterfaceError, sa_exc.TimeoutError)


class Action(StrEnum):
    NONE = "none"  # the job belongs to another attempt: leave it alone
    FAIL = "fail"
    RETRY = "retry"  # requeue_or_fail


@dataclass(frozen=True, slots=True)
class Failure:
    action: Action
    code: str
    reraise: bool  # raise JobFailedError to RQ (unexpected or transient), else return


def classify(exc: BaseException) -> Failure:
    """What a failed attempt does to its job. Most specific first."""
    match exc:
        case JobLostError():
            return Failure(Action.NONE, JobErrorCode.WORKER_LOST, reraise=False)
        case ImportFileError(code=code):
            return Failure(Action.FAIL, code, reraise=False)
        case ObjectNotFoundError():
            return Failure(Action.FAIL, JobErrorCode.FILE_MISSING, reraise=False)
        case JobTimeoutException():
            return Failure(Action.FAIL, JobErrorCode.JOB_TIMEOUT, reraise=False)
        case (
            StorageNotConfiguredError()
            | InvalidStorageKeyError()
            | ObjectTooLargeError()
            | ObjectAlreadyExistsError()
        ):  # permanent: the same call fails the same way again
            return Failure(Action.FAIL, JobErrorCode.INTERNAL_ERROR, reraise=True)
        case StorageError():
            return Failure(Action.RETRY, JobErrorCode.TRANSIENT_ERROR, reraise=True)
        case _ if isinstance(exc, _TRANSIENT_DB_ERRORS):
            return Failure(Action.RETRY, JobErrorCode.TRANSIENT_ERROR, reraise=True)
        case _:
            return Failure(Action.FAIL, JobErrorCode.INTERNAL_ERROR, reraise=True)


def _ids(job: ProcessingJob) -> dict[str, object]:
    return {"processing_job_id": str(job.id), "job_type": job.job_type}


def enqueue_job(session_factory: sessionmaker[Session], redis: Redis, job: ProcessingJob) -> Job:
    """Put one delivery of ``job`` on the default queue, then record ``enqueued_at``.

    The caller has committed the job. Enqueue first, timestamp second: a crash in between only
    lets the sweep claim the job early, and a second delivery is harmless (``start_job``).
    """
    meta: dict[str, object] | None = (
        {"request_id": job.request_id} if job.request_id is not None else None
    )
    rq_job = enqueue(
        Queue(DEFAULT_QUEUE, connection=redis),
        run_processing_job,
        args=(str(job.id),),
        meta=meta,
        job_id=f"pj-{job.id}-{uuid.uuid4().hex[:8]}",
        timeout=IMPORT_JOB_TIMEOUT_S,
        result_ttl=0,
        failure_ttl=FAILURE_TTL_S,
    )
    with session_factory.begin() as session:
        jobs.mark_enqueued(session, job.id)
    return rq_job


def sweep_stale_jobs(redis: Redis) -> int:
    """Requeue lost jobs, claim unstarted ones, and enqueue them; return how many."""
    session_factory = get_sessionmaker()
    with session_factory.begin() as session:
        to_enqueue = jobs.recover_stale_jobs(session)
    for job in to_enqueue:
        try:
            enqueue_job(session_factory, redis, job)
        except Exception as exc:  # the next sweep claims it again
            logger.warning(
                "stale job enqueue failed", extra=_ids(job) | {"exc_type": type(exc).__name__}
            )
    if to_enqueue:
        logger.info("stale jobs recovered", extra={"count": len(to_enqueue)})
    return len(to_enqueue)


def run_processing_job(processing_job_id: str) -> None:
    """The RQ job function: start the job, run it, record how it ended."""
    # A forked work horse must not reuse the pooled connections it inherited from the worker
    # (the sweep's); close=False leaves them to the parent.
    get_engine().dispose(close=False)
    session_factory = get_sessionmaker()
    job_id = uuid.UUID(processing_job_id)
    try:
        with session_factory.begin() as session:
            job = jobs.start_job(session, job_id)
    except Exception as exc:
        # No attempt token: the sweep claims the still-queued job after 10 minutes.
        logger.warning(
            "job start failed",
            extra={"processing_job_id": processing_job_id, "exc_type": type(exc).__name__},
        )
        raise JobFailedError(JobErrorCode.TRANSIENT_ERROR) from None
    if job is None:
        logger.info("job delivery ignored", extra={"processing_job_id": processing_job_id})
        return

    attempt = job.attempts
    logger.info("job started", extra=_ids(job) | {"attempt": attempt})
    try:
        if job.job_type != JobType.IMPORT:  # the only type (CHECK); M2-08 adds media download
            raise ValueError("unknown job type")
        import_job.run(session_factory, get_storage(), job.id, attempt)
    except Exception as exc:
        _handle_failure(session_factory, job, attempt, exc)


def _handle_failure(
    session_factory: sessionmaker[Session],
    job: ProcessingJob,
    attempt: int,
    exc: Exception,
) -> None:
    failure = classify(exc)
    extra = _ids(job) | {"attempt": attempt, "code": failure.code, "exc_type": type(exc).__name__}
    if failure.action is Action.NONE:
        logger.warning("job lost", extra=extra)
        return
    try:
        with session_factory.begin() as session:
            if failure.action is Action.RETRY:
                after = jobs.requeue_or_fail(session, job.id, attempt, failure.code)
            else:
                after = jobs.fail(session, job.id, attempt, failure.code)
    except Exception as transition_exc:
        # Still running in the database: the sweep finds it after 5 minutes.
        logger.error(
            "job transition failed", extra=extra | {"exc_type": type(transition_exc).__name__}
        )
        raise JobFailedError(JobErrorCode.TRANSIENT_ERROR) from None
    if after is None:
        logger.warning("job lost", extra=extra)
        return

    # exc_info: the JSON formatter prints it only in development (ADR 0003).
    logger.warning("job failed", extra=extra | {"status": after.status}, exc_info=exc)
    if after.status == JobStatus.QUEUED:
        _enqueue_again(session_factory, after)
    if failure.reraise:
        raise JobFailedError(failure.code) from None


def _enqueue_again(session_factory: sessionmaker[Session], job: ProcessingJob) -> None:
    """Best effort: if this fails, the sweep claims the queued job after 10 minutes."""
    current = get_current_job()
    if current is None:
        return
    try:
        enqueue_job(session_factory, current.connection, job)
    except Exception as exc:
        logger.warning("job enqueue failed", extra=_ids(job) | {"exc_type": type(exc).__name__})
