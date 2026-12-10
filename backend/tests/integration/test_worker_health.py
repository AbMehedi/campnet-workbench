"""Worker health and job correlation against real Redis and an in-process RQ worker (plan 0004)."""

import json
import logging
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from redis import Redis
from rq import Queue, Worker
from rq.defaults import DEFAULT_MAINTENANCE_TASK_INTERVAL
from rq.job import JobStatus
from rq.registry import FailedJobRegistry

from app.core.config import Settings
from app.core.logging import FirstLineFilter, JsonFormatter, configure_logging, request_id_var
from app.db.redis import request_redis_client
from app.processing.health import LOCK_KEY, PENDING_SINCE_KEY, STALE_AFTER_S, redis_now
from app.processing.queues import DEFAULT_QUEUE, HEALTH_QUEUE, enqueue
from app.worker import (
    SWEEP_INTERVAL_S,
    WORKER_TTL_S,
    CampnetWorker,
    CorrelatedSimpleWorker,
    StaleJobSweepMixin,
    build_worker,
)

ALLOWED = {
    "status": {"ok", "pending", "degraded"},
    "workers": {"ok", "none", "unknown"},
    "jobs": {"ok", "pending", "stale", "unknown"},
}


def logging_job() -> None:
    """Job used by the correlation test (must be importable by RQ)."""
    logging.getLogger("campnet.test.job").info("inside job")


def failing_job() -> None:
    raise ValueError("synthetic failure\nsecond line with details")


@pytest.fixture
def worker_logging() -> Iterator[None]:
    """configure_logging changes global state: restore handlers, level and record factory."""
    root = logging.getLogger()
    handlers, level, factory = list(root.handlers), root.level, logging.getLogRecordFactory()
    configure_logging("worker", "INFO", include_traceback=False, first_line_only=("rq",))
    try:
        yield
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        logging.setLogRecordFactory(factory)


def _get(client: TestClient) -> tuple[int, dict[str, object]]:
    resp = client.get("/api/v1/health/worker")
    body = resp.json()
    # Exactly the allowed keys and values: no names, hosts, queue sizes or job IDs.
    assert set(body) == {"status", "checks"}
    assert set(body["checks"]) == {"workers", "jobs"}
    assert body["status"] in ALLOWED["status"]
    assert body["checks"]["workers"] in ALLOWED["workers"]
    assert body["checks"]["jobs"] in ALLOWED["jobs"]
    assert resp.headers["cache-control"] == "no-store"
    return resp.status_code, body


def _run_health_worker(redis: Redis) -> None:
    CorrelatedSimpleWorker([Queue(HEALTH_QUEUE, connection=redis)], connection=redis).work(
        burst=True
    )


@pytest.fixture
def main_worker(redis_client: Redis) -> Iterator[CampnetWorker]:
    """A registered (live) main worker that never actually works."""
    worker = build_worker(DEFAULT_QUEUE, redis_client)
    worker.register_birth()  # type: ignore[no-untyped-call]
    try:
        yield worker
    finally:
        worker.register_death()  # type: ignore[no-untyped-call]


def test_build_worker_settings(redis_client: Redis) -> None:
    worker = build_worker(HEALTH_QUEUE, redis_client)
    assert worker.queue_names() == [HEALTH_QUEUE]
    assert worker.worker_ttl == WORKER_TTL_S
    assert worker.log_job_description is False
    # Only the default worker sweeps stale processing jobs every minute (M2-05a2).
    assert worker.maintenance_interval == DEFAULT_MAINTENANCE_TASK_INTERVAL
    assert build_worker(DEFAULT_QUEUE, redis_client).maintenance_interval == SWEEP_INTERVAL_S == 60
    # The forking production worker sweeps too, and still runs RQ's own maintenance.
    mro = type(build_worker(DEFAULT_QUEUE, redis_client)).__mro__
    assert mro.index(StaleJobSweepMixin) < mro.index(Worker)
    assert CampnetWorker.run_maintenance_tasks is StaleJobSweepMixin.run_maintenance_tasks


def test_no_worker_is_degraded(api_client: TestClient) -> None:
    status, body = _get(api_client)
    assert status == 503
    assert body["checks"] == {"workers": "none", "jobs": "pending"}


def test_health_only_worker_is_not_a_main_worker(
    api_client: TestClient, redis_client: Redis
) -> None:
    worker = build_worker(HEALTH_QUEUE, redis_client)
    worker.register_birth()  # type: ignore[no-untyped-call]
    try:
        _, body = _get(api_client)
    finally:
        worker.register_death()  # type: ignore[no-untyped-call]
    assert body["checks"]["workers"] == "none"  # type: ignore[index]


def test_rate_limit_enqueues_one_canary(
    api_client: TestClient, redis_client: Redis, main_worker: CampnetWorker
) -> None:
    _get(api_client)
    _get(api_client)
    assert Queue(HEALTH_QUEUE, connection=redis_client).count == 1
    assert Queue(DEFAULT_QUEUE, connection=redis_client).count == 0


def test_full_path_pending_then_ok(
    api_client: TestClient, redis_client: Redis, main_worker: CampnetWorker
) -> None:
    status, body = _get(api_client)
    assert (status, body["status"], body["checks"]) == (
        200,
        "pending",
        {"workers": "ok", "jobs": "pending"},
    )

    _run_health_worker(redis_client)

    status, body = _get(api_client)
    assert (status, body) == (200, {"status": "ok", "checks": {"workers": "ok", "jobs": "ok"}})
    assert redis_client.get(PENDING_SINCE_KEY) is None


def test_unanswered_canary_goes_stale(
    api_client: TestClient, redis_client: Redis, main_worker: CampnetWorker
) -> None:
    # Redis time can't be controlled: backdate the oldest unanswered canary instead.
    redis_client.set(PENDING_SINCE_KEY, redis_now(redis_client) - STALE_AFTER_S - 1)
    redis_client.set(LOCK_KEY, 1, ex=30)
    status, body = _get(api_client)
    assert (status, body["status"], body["checks"]) == (
        503,
        "degraded",
        {"workers": "ok", "jobs": "stale"},
    )


def test_request_client_keeps_short_timeout(
    api_client: TestClient, main_worker: CampnetWorker, test_settings: Settings
) -> None:
    """Building rq.Worker objects on the request client would raise its socket timeout."""
    _get(api_client)
    client = request_redis_client(test_settings.redis_url)
    assert client.connection_pool.connection_kwargs["socket_timeout"] == 2


@pytest.mark.usefixtures("worker_logging")
def test_failing_job_is_recorded_and_worker_survives(
    redis_client: Redis, caplog: pytest.LogCaptureFixture
) -> None:
    queue = Queue(DEFAULT_QUEUE, connection=redis_client)
    failed = enqueue(queue, failing_job)
    ok = enqueue(queue, logging_job)

    with caplog.at_level(logging.INFO):
        CorrelatedSimpleWorker([queue], connection=redis_client).work(burst=True)

    assert failed.id in FailedJobRegistry(queue=queue).get_job_ids()
    assert ok.get_status() == JobStatus.FINISHED  # the worker kept going
    errors = [r for r in caplog.records if r.name.startswith("rq.") and r.levelno >= logging.ERROR]
    assert errors
    for record in errors:
        entry = json.loads(JsonFormatter("worker").format(record))
        assert entry["job_id"] == failed.id
    for record in errors:  # what the worker's handler does to rq.* lines
        FirstLineFilter("rq").filter(record)
        assert "second line" not in record.getMessage()


@pytest.mark.usefixtures("worker_logging")
def test_job_logs_carry_job_and_request_ids(
    redis_client: Redis, caplog: pytest.LogCaptureFixture
) -> None:
    queue = Queue(DEFAULT_QUEUE, connection=redis_client)
    token = request_id_var.set("req-correlate-1")
    try:
        job = enqueue(queue, logging_job)
    finally:
        request_id_var.reset(token)

    with caplog.at_level(logging.INFO):
        CorrelatedSimpleWorker([queue], connection=redis_client).work(burst=True)

    inside = [r for r in caplog.records if r.name == "campnet.test.job"]
    assert len(inside) == 1
    entry = json.loads(JsonFormatter("worker").format(inside[0]))
    assert (entry["job_id"], entry["request_id"]) == (job.id, "req-correlate-1")
    # RQ's own success line is written inside execute_job too.
    rq_lines = [r for r in caplog.records if r.name.startswith("rq.") and "OK" in r.getMessage()]
    assert rq_lines
    assert all(json.loads(JsonFormatter("worker").format(r))["job_id"] == job.id for r in rq_lines)
