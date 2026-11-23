"""Worker health evaluation, canary requests, enqueue helper and job correlation (plan 0004)."""

import json
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from rq import Queue
from rq.job import Job

from app.api.deps import get_redis
from app.core.logging import JsonFormatter, configure_logging, job_id_var, request_id_var
from app.main import app
from app.processing import health
from app.processing.health import (
    ENQUEUE_INTERVAL_S,
    LOCK_KEY,
    PENDING_SINCE_KEY,
    STALE_AFTER_S,
    HealthStatus,
    JobsCheck,
    WorkerHealth,
    WorkersCheck,
    evaluate_worker_health,
    request_canary,
)
from app.processing.queues import HEALTH_QUEUE, enqueue
from app.worker import CorrelatedJobMixin, parse_args

NOW = 1_000_000.0


# --- evaluate_worker_health ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("last_ok", "pending_since", "live", "workers", "jobs", "status"),
    [
        (NOW - 5, None, 1, WorkersCheck.OK, JobsCheck.OK, HealthStatus.OK),
        (NOW - STALE_AFTER_S, None, 1, WorkersCheck.OK, JobsCheck.OK, HealthStatus.OK),
        (None, NOW, 1, WorkersCheck.OK, JobsCheck.PENDING, HealthStatus.PENDING),  # after idle
        (None, NOW - STALE_AFTER_S, 1, WorkersCheck.OK, JobsCheck.PENDING, HealthStatus.PENDING),
        (None, NOW - STALE_AFTER_S - 1, 1, WorkersCheck.OK, JobsCheck.STALE, HealthStatus.DEGRADED),
        (NOW - STALE_AFTER_S - 1, None, 1, WorkersCheck.OK, JobsCheck.STALE, HealthStatus.DEGRADED),
        (None, None, 1, WorkersCheck.OK, JobsCheck.STALE, HealthStatus.DEGRADED),
        (NOW - 5, None, 0, WorkersCheck.NONE, JobsCheck.OK, HealthStatus.DEGRADED),
        (None, NOW, 0, WorkersCheck.NONE, JobsCheck.PENDING, HealthStatus.DEGRADED),
    ],
)
def test_evaluate_worker_health(
    last_ok: float | None,
    pending_since: float | None,
    live: int,
    workers: WorkersCheck,
    jobs: JobsCheck,
    status: HealthStatus,
) -> None:
    result = evaluate_worker_health(
        now=NOW, last_ok=last_ok, pending_since=pending_since, live_workers=live
    )
    assert (result.workers, result.jobs, result.status) == (workers, jobs, status)


def test_unknown_is_degraded() -> None:
    assert health.UNAVAILABLE.status is HealthStatus.DEGRADED


# --- request_canary / check_worker_health with a fake Redis and clock ------------------------


class FakeRedis:
    """Just enough of redis-py for the health module: SET NX/EX, GET, DELETE, TIME."""

    def __init__(self) -> None:
        self.now = NOW
        self.data: dict[str, tuple[bytes, float | None]] = {}

    def time(self) -> tuple[int, int]:
        return int(self.now), int((self.now % 1) * 1_000_000)

    def _alive(self, key: str) -> bool:
        item = self.data.get(key)
        if item is None:
            return False
        if item[1] is not None and item[1] <= self.now:
            del self.data[key]
            return False
        return True

    def set(self, key: str, value: object, nx: bool = False, ex: int | None = None) -> bool:
        if nx and self._alive(key):
            return False
        self.data[key] = (str(value).encode(), None if ex is None else self.now + ex)
        return True

    def get(self, key: str) -> bytes | None:
        return self.data[key][0] if self._alive(key) else None

    def delete(self, key: str) -> None:
        self.data.pop(key, None)

    def exists(self, *keys: str | bytes) -> int:
        return sum(self._alive(k.decode() if isinstance(k, bytes) else k) for k in keys)

    def smembers(self, key: str) -> list[bytes]:  # `set` is shadowed by the method above
        return [b"rq:worker:main"] if key == "rq:workers:default" else []

    def eval(self, script: str, numkeys: int, key: str, expected: bytes) -> int:
        assert numkeys == 1 and "DEL" in script  # only the compare-and-delete script
        if self.get(key) == expected:
            self.delete(key)
            return 1
        return 0


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRedis]:
    redis = FakeRedis()
    enqueued: list[str] = []
    monkeypatch.setattr(health, "enqueue", lambda queue, func, **_: enqueued.append(queue.name))
    redis.set("rq:worker:main", "live")
    redis.enqueued = enqueued  # type: ignore[attr-defined]
    yield redis


def test_request_canary_is_rate_limited(fake_redis: FakeRedis) -> None:
    assert request_canary(fake_redis) is True  # type: ignore[arg-type]
    fake_redis.now += ENQUEUE_INTERVAL_S - 1
    assert request_canary(fake_redis) is False  # type: ignore[arg-type]
    fake_redis.now += 1
    assert request_canary(fake_redis) is True  # type: ignore[arg-type]
    assert fake_redis.enqueued == [HEALTH_QUEUE, HEALTH_QUEUE]  # type: ignore[attr-defined]
    # pending_since keeps the oldest unanswered canary
    assert fake_redis.get(PENDING_SINCE_KEY) == str(NOW).encode()


def test_request_canary_releases_lock_when_enqueue_fails(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise ConnectionError("redis://:secret@host refused")

    monkeypatch.setattr(health, "enqueue", broken)
    with pytest.raises(ConnectionError):
        request_canary(fake_redis)  # type: ignore[arg-type]
    assert fake_redis.get(LOCK_KEY) is None


def test_first_call_after_idle_is_pending_then_ok(fake_redis: FakeRedis) -> None:
    first = health.check_worker_health(fake_redis)  # type: ignore[arg-type]
    assert (first.jobs, first.status) == (JobsCheck.PENDING, HealthStatus.PENDING)

    fake_redis.now += 3
    fake_redis.set(health.LAST_OK_KEY, fake_redis.now)  # the canary ran
    second = health.check_worker_health(fake_redis)  # type: ignore[arg-type]
    assert second == WorkerHealth(WorkersCheck.OK, JobsCheck.OK)
    assert fake_redis.get(PENDING_SINCE_KEY) is None  # answered canary cleared


def test_polling_cannot_keep_pending_alive(fake_redis: FakeRedis) -> None:
    """A monitor polling every 10 s against a worker that never runs the canary."""
    start = fake_redis.now
    results = []
    while fake_redis.now <= start + STALE_AFTER_S + 10:
        results.append((fake_redis.now - start, health.check_worker_health(fake_redis).jobs))  # type: ignore[arg-type]
        fake_redis.now += 10
    assert all(jobs is JobsCheck.PENDING for t, jobs in results if t <= STALE_AFTER_S)
    assert all(jobs is JobsCheck.STALE for t, jobs in results if t > STALE_AFTER_S)


def test_concurrent_call_holding_lock_reports_pending(fake_redis: FakeRedis) -> None:
    """Another call took the lock but hasn't set pending_since yet: not a 503."""
    fake_redis.set(health.LAST_OK_KEY, NOW - 600)
    fake_redis.set(LOCK_KEY, 1, ex=ENQUEUE_INTERVAL_S)
    result = health.check_worker_health(fake_redis)  # type: ignore[arg-type]
    assert (result.jobs, result.status) == (JobsCheck.PENDING, HealthStatus.PENDING)


def test_lock_does_not_extend_an_overdue_canary() -> None:
    result = evaluate_worker_health(
        now=NOW,
        last_ok=None,
        pending_since=NOW - STALE_AFTER_S - 1,
        live_workers=1,
        canary_recently_enqueued=True,
    )
    assert result.jobs is JobsCheck.STALE


def test_answered_canary_is_cleared_only_if_unchanged(fake_redis: FakeRedis) -> None:
    fake_redis.set(PENDING_SINCE_KEY, NOW - 10)
    fake_redis.set(health.LAST_OK_KEY, NOW - 5)
    fake_redis.set(LOCK_KEY, 1, ex=ENQUEUE_INTERVAL_S)  # no new canary this call
    health.check_worker_health(fake_redis)  # type: ignore[arg-type]
    assert fake_redis.get(PENDING_SINCE_KEY) is None
    # compare-and-delete leaves a value that changed in the meantime alone
    fake_redis.set(PENDING_SINCE_KEY, NOW)
    assert fake_redis.eval("DEL", 1, PENDING_SINCE_KEY, str(NOW - 10).encode()) == 0
    assert fake_redis.get(PENDING_SINCE_KEY) == str(NOW).encode()


def test_count_live_workers_ignores_expired_keys(fake_redis: FakeRedis) -> None:
    assert health.count_live_workers(fake_redis, "default") == 1  # type: ignore[arg-type]
    fake_redis.delete("rq:worker:main")  # key expired, still listed in the set
    assert health.count_live_workers(fake_redis, "default") == 0  # type: ignore[arg-type]
    assert health.count_live_workers(fake_redis, "health") == 0  # type: ignore[arg-type]


def test_check_worker_health_never_raises(fake_redis: FakeRedis, caplog: Any) -> None:
    def broken(*_: object, **__: object) -> None:
        raise ConnectionError("redis://:secret@host refused")

    fake_redis.get = broken  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        assert health.check_worker_health(fake_redis) is health.UNAVAILABLE  # type: ignore[arg-type]
    assert "secret" not in caplog.text
    assert caplog.records[-1].exc_type == "ConnectionError"


# --- endpoint ------------------------------------------------------------------------------


def test_worker_endpoint_reports_unknown_without_leaking() -> None:
    class BrokenRedis:
        def get(self, *_: object) -> None:
            raise ConnectionError("redis://:secret@cache:6379/0 refused")

    app.dependency_overrides[get_redis] = BrokenRedis
    try:
        resp = TestClient(app).get("/api/v1/health/worker")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 503
    assert resp.json() == {
        "status": "degraded",
        "checks": {"workers": "unknown", "jobs": "unknown"},
    }
    assert resp.headers["cache-control"] == "no-store"
    assert "secret" not in resp.text


# --- enqueue helper ------------------------------------------------------------------------


class RecordingQueue:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def enqueue_call(self, func: object, **kwargs: Any) -> object:
        self.calls.append({"func": func, **kwargs})
        return "job"


def _job_func(*_: object) -> None:
    pass


def test_enqueue_puts_request_id_in_meta_at_creation() -> None:
    queue = RecordingQueue()
    token = request_id_var.set("req-123")
    try:
        enqueue(
            queue,  # type: ignore[arg-type]
            _job_func,
            args=(1, 2),
            kwargs={"timeout": "a job argument, not an RQ option"},
            meta={"kind": "test"},
            timeout=10,
        )
    finally:
        request_id_var.reset(token)
    (call,) = queue.calls
    assert call["meta"] == {"kind": "test", "request_id": "req-123"}
    assert call["args"] == (1, 2)
    assert call["kwargs"] == {"timeout": "a job argument, not an RQ option"}
    assert call["timeout"] == 10


def test_enqueue_without_request_context() -> None:
    queue = RecordingQueue()
    enqueue(queue, _job_func)  # type: ignore[arg-type]
    assert queue.calls[0]["meta"] == {}


# --- worker: correlation mixin, CLI, construction -------------------------------------------


class _Base:
    def execute_job(self, job: Job, queue: Queue) -> Any:
        logging.getLogger("campnet.test").info("inside job")
        return job_id_var.get(), request_id_var.get()


class _Correlated(CorrelatedJobMixin, _Base):
    pass


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        ({"request_id": "req-abc"}, "req-abc"),
        ({"request_id": "bad\nid"}, None),
        ({"request_id": "x" * 129}, None),
        ({"request_id": 42}, None),
        ({}, None),
    ],
)
def test_mixin_sets_and_resets_ids(meta: dict[str, object], expected: str | None) -> None:
    job = SimpleNamespace(id="job-1", meta=meta)
    assert _Correlated().execute_job(job, None) == ("job-1", expected)  # type: ignore[arg-type]
    assert job_id_var.get() is None and request_id_var.get() is None


def test_formatter_emits_job_id() -> None:
    record = logging.LogRecord("rq.worker", logging.INFO, __file__, 1, "Job OK", None, None)
    assert json.loads(JsonFormatter("worker").format(record))["job_id"] is None
    record.campnet_job_id = "job-1"
    assert json.loads(JsonFormatter("worker").format(record))["job_id"] == "job-1"


def test_library_extra_job_id_does_not_collide() -> None:
    """RQ logs job failures with extra={"job_id": ...}; that must not raise KeyError."""
    configure_logging("worker", "INFO", include_traceback=False)
    record = logging.getLogger("rq.worker").makeRecord(
        "rq.worker", logging.ERROR, __file__, 1, "failed", (), None, extra={"job_id": "job-9"}
    )
    assert json.loads(JsonFormatter("worker").format(record))["job_id"] == "job-9"


def test_parse_args() -> None:
    assert parse_args([]).queue == "default"
    assert parse_args(["--queue", "health"]).queue == "health"
    with pytest.raises(SystemExit):
        parse_args(["--queue", "other"])
