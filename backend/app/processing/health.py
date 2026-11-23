"""Worker health: a canary job plus a passive, non-blocking evaluation (design §14.2, plan 0004).

- ``checks.workers``: a main worker (queue ``default``) is alive — its RQ registry key exists.
- ``checks.jobs``: a canary on the ``health`` queue, run by the separate health worker, has
  completed recently. Callers enqueue it at most once per ``ENQUEUE_INTERVAL_S``; the oldest
  unanswered canary is remembered so ``pending`` can't last longer than ``STALE_AFTER_S``.

All times come from Redis ``TIME``, so clock skew between containers doesn't matter.
"""

import logging
from dataclasses import dataclass
from enum import StrEnum

from redis import Redis
from rq import Queue
from rq.job import get_current_job
from rq.worker_registration import WORKERS_BY_QUEUE_KEY

from app.processing.queues import DEFAULT_QUEUE, HEALTH_QUEUE, enqueue

logger = logging.getLogger(__name__)

_PREFIX = "campnet:health:canary:"
LOCK_KEY = _PREFIX + "lock"
PENDING_SINCE_KEY = _PREFIX + "pending_since"
LAST_OK_KEY = _PREFIX + "last_ok"

ENQUEUE_INTERVAL_S = 30
STALE_AFTER_S = 120
CANARY_TIMEOUT_S = 10
LAST_OK_TTL_S = 24 * 3600

_DELETE_IF_EQUAL = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""


class WorkersCheck(StrEnum):
    OK = "ok"
    NONE = "none"
    UNKNOWN = "unknown"


class JobsCheck(StrEnum):
    OK = "ok"
    PENDING = "pending"
    STALE = "stale"
    UNKNOWN = "unknown"


class HealthStatus(StrEnum):
    OK = "ok"
    PENDING = "pending"
    DEGRADED = "degraded"


@dataclass(frozen=True)
class WorkerHealth:
    workers: WorkersCheck
    jobs: JobsCheck

    @property
    def status(self) -> HealthStatus:
        if self.workers is not WorkersCheck.OK or self.jobs in (JobsCheck.STALE, JobsCheck.UNKNOWN):
            return HealthStatus.DEGRADED
        if self.jobs is JobsCheck.PENDING:
            return HealthStatus.PENDING
        return HealthStatus.OK


UNAVAILABLE = WorkerHealth(WorkersCheck.UNKNOWN, JobsCheck.UNKNOWN)


def redis_now(redis: Redis) -> float:
    seconds, micros = redis.time()
    return seconds + micros / 1_000_000


def canary() -> None:
    """No-op job: record that a worker picked up and ran a job."""
    job = get_current_job()
    if job is None:  # only meaningful inside a worker
        raise RuntimeError("canary must run as an RQ job")
    job.connection.set(LAST_OK_KEY, redis_now(job.connection), ex=LAST_OK_TTL_S)


def _read_float(redis: Redis, key: str) -> float | None:
    value = redis.get(key)
    return None if value is None else float(value)


def request_canary(redis: Redis) -> bool:
    """Enqueue a canary unless one was enqueued in the last ``ENQUEUE_INTERVAL_S``."""
    if not redis.set(LOCK_KEY, 1, nx=True, ex=ENQUEUE_INTERVAL_S):
        return False
    try:
        # NX: keep the oldest unanswered canary, so polling can't keep "pending" alive.
        redis.set(PENDING_SINCE_KEY, redis_now(redis), nx=True)
        enqueue(
            Queue(HEALTH_QUEUE, connection=redis),
            canary,
            timeout=CANARY_TIMEOUT_S,
            ttl=STALE_AFTER_S,
            result_ttl=0,
            failure_ttl=600,
        )
    except Exception:
        redis.delete(LOCK_KEY)  # let the next call retry instead of waiting out the lock
        raise
    return True


def count_live_workers(redis: Redis, queue_name: str) -> int:
    """Workers registered on ``queue_name`` whose registry key hasn't expired.

    Reads RQ's registry directly: constructing ``rq.Worker`` objects (``Worker.all``) would
    raise the shared request client's socket timeout to the worker's dequeue timeout.
    """
    keys = list(redis.smembers(WORKERS_BY_QUEUE_KEY % queue_name))
    return int(redis.exists(*keys)) if keys else 0


def evaluate_worker_health(
    *,
    now: float,
    last_ok: float | None,
    pending_since: float | None,
    live_workers: int,
    canary_recently_enqueued: bool = False,
) -> WorkerHealth:
    workers = WorkersCheck.OK if live_workers > 0 else WorkersCheck.NONE
    if last_ok is not None and now - last_ok <= STALE_AFTER_S:
        jobs = JobsCheck.OK
    elif pending_since is not None:
        jobs = JobsCheck.PENDING if now - pending_since <= STALE_AFTER_S else JobsCheck.STALE
    elif canary_recently_enqueued:
        jobs = JobsCheck.PENDING
    else:
        jobs = JobsCheck.STALE
    return WorkerHealth(workers, jobs)


def check_worker_health(redis: Redis) -> WorkerHealth:
    """Read state, clear an answered canary, request a new one, evaluate. Never raises."""
    try:
        last_ok = _read_float(redis, LAST_OK_KEY)
        raw_pending = redis.get(PENDING_SINCE_KEY)
        if last_ok is not None and raw_pending is not None and last_ok >= float(raw_pending):
            # Compare-and-delete: a concurrent call may already have replaced it.
            redis.eval(_DELETE_IF_EQUAL, 1, PENDING_SINCE_KEY, raw_pending)
        request_canary(redis)
        return evaluate_worker_health(
            now=redis_now(redis),
            last_ok=last_ok,
            pending_since=_read_float(redis, PENDING_SINCE_KEY),
            live_workers=count_live_workers(redis, DEFAULT_QUEUE),
            # A concurrent call may hold the lock but not have set pending_since yet: the lock
            # alone proves a canary was enqueued within ENQUEUE_INTERVAL_S.
            canary_recently_enqueued=bool(redis.exists(LOCK_KEY)),
        )
    except Exception as exc:
        # Type only: Redis/RQ messages can contain connection details.
        logger.warning("worker health check failed", extra={"exc_type": type(exc).__name__})
        return UNAVAILABLE
