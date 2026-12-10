"""Job function pieces without services (plan M2-05a2): failure table, reader, enqueue."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace
from typing import Any, cast

import pytest
from redis import Redis
from rq.timeouts import JobTimeoutException
from sqlalchemy import exc as sa_exc

from app.core.logging import ALLOWED_EXTRA_FIELDS
from app.ingestion.issues import FileErrorCode, ImportFileError
from app.processing import jobs as pj
from app.processing.errors import JobFailedError, JobLostError
from app.processing.import_job import HeartbeatReader
from app.processing.queues import DEFAULT_QUEUE
from app.services import jobs as job_service
from app.services.imports import ImportBatchStateError, ImportInvariantError
from app.storage import (
    InvalidStorageKeyError,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    ObjectTooLargeError,
    StorageError,
    StorageNotConfiguredError,
)

A, F, R = pj.Action.NONE, pj.Action.FAIL, pj.Action.RETRY


def _db_error(cls: type[sa_exc.DBAPIError]) -> sa_exc.DBAPIError:
    return cls("SELECT 'synthetic'", {}, Exception("server said something"))


@pytest.mark.parametrize(
    ("exc", "action", "code", "reraise"),
    [
        (JobLostError(), A, "WORKER_LOST", False),
        (ImportFileError(FileErrorCode.INVALID_JSON), F, "INVALID_JSON", False),
        (ImportFileError(FileErrorCode.FILE_INTEGRITY_ERROR), F, "FILE_INTEGRITY_ERROR", False),
        (ObjectNotFoundError(), F, "FILE_MISSING", False),
        (JobTimeoutException("synthetic"), F, "JOB_TIMEOUT", False),
        (StorageNotConfiguredError(), F, "INTERNAL_ERROR", True),
        (InvalidStorageKeyError(), F, "INTERNAL_ERROR", True),
        (StorageError("synthetic"), R, "TRANSIENT_ERROR", True),
        (ObjectTooLargeError(), F, "INTERNAL_ERROR", True),
        (ObjectAlreadyExistsError(), F, "INTERNAL_ERROR", True),
        (_db_error(sa_exc.OperationalError), R, "TRANSIENT_ERROR", True),
        (_db_error(sa_exc.InterfaceError), R, "TRANSIENT_ERROR", True),
        (sa_exc.TimeoutError("pool"), R, "TRANSIENT_ERROR", True),
        (_db_error(sa_exc.IntegrityError), F, "INTERNAL_ERROR", True),
        (ImportBatchStateError("synthetic"), F, "INTERNAL_ERROR", True),
        (ImportInvariantError("synthetic"), F, "INTERNAL_ERROR", True),
        (ValueError("ভাষা"), F, "INTERNAL_ERROR", True),
    ],
)
def test_classify(exc: Exception, action: pj.Action, code: str, reraise: bool) -> None:
    assert pj.classify(exc) == pj.Failure(action, code, reraise)


class _FakeSessionFactory:
    """``begin()`` yields a dummy session; ``fail_on_begin`` makes the transition itself fail."""

    def __init__(self, *, fail_on_begin: bool = False) -> None:
        self.fail_on_begin = fail_on_begin

    @contextmanager
    def begin(self) -> Iterator[object]:
        if self.fail_on_begin:
            raise _db_error(sa_exc.OperationalError)
        yield object()


def _job() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), job_type="import", request_id=None)


@pytest.fixture
def transitions(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Fake fail/requeue_or_fail; requeue leaves the job queued, fail ends it failed."""
    calls: dict[str, list[str]] = {"fail": [], "requeue": [], "enqueue": []}

    def fail(_s: object, job_id: uuid.UUID, _attempt: int, code: str) -> Any:
        calls["fail"].append(code)
        return SimpleNamespace(id=job_id, job_type="import", status="failed", request_id=None)

    def requeue(_s: object, job_id: uuid.UUID, _attempt: int, code: str) -> Any:
        calls["requeue"].append(code)
        return SimpleNamespace(id=job_id, job_type="import", status="queued", request_id=None)

    monkeypatch.setattr(job_service, "fail", fail)
    monkeypatch.setattr(job_service, "requeue_or_fail", requeue)
    monkeypatch.setattr(pj, "_enqueue_again", lambda _sf, _job: calls["enqueue"].append("x"))
    return calls


def _handle(exc: Exception, sf: Any = None) -> None:
    pj._handle_failure(cast(Any, sf or _FakeSessionFactory()), _job(), 1, exc)


def test_permanent_file_error_fails_and_returns(transitions: dict[str, list[str]]) -> None:
    _handle(ImportFileError(FileErrorCode.INVALID_JSON))
    assert transitions == {"fail": ["INVALID_JSON"], "requeue": [], "enqueue": []}


def test_lost_job_changes_nothing(transitions: dict[str, list[str]]) -> None:
    _handle(JobLostError())
    assert transitions == {"fail": [], "requeue": [], "enqueue": []}


def test_transient_error_requeues_enqueues_and_raises_the_code_only(
    transitions: dict[str, list[str]],
) -> None:
    original = _db_error(sa_exc.OperationalError)
    with pytest.raises(JobFailedError) as caught:
        try:
            raise original
        except Exception as exc:  # as in run_processing_job: handled inside an except block
            _handle(exc)
    assert transitions == {"fail": [], "requeue": ["TRANSIENT_ERROR"], "enqueue": ["x"]}
    assert str(caught.value) == "TRANSIENT_ERROR"
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_unexpected_error_fails_and_raises_the_code_only(
    transitions: dict[str, list[str]],
) -> None:
    with pytest.raises(JobFailedError) as caught:
        _handle(ValueError("ভাষা synthetic text"))
    assert transitions["fail"] == ["INTERNAL_ERROR"]
    assert str(caught.value) == "INTERNAL_ERROR"
    assert "ভাষা" not in repr(caught.value)


def test_failing_transition_raises_transient(transitions: dict[str, list[str]]) -> None:
    with pytest.raises(JobFailedError, match="^TRANSIENT_ERROR$"):
        _handle(
            ImportFileError(FileErrorCode.INVALID_JSON), _FakeSessionFactory(fail_on_begin=True)
        )
    assert transitions == {"fail": [], "requeue": [], "enqueue": []}


def test_transition_that_matches_nothing_is_a_lost_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(job_service, "fail", lambda *_a: None)
    _handle(ValueError("synthetic"))  # no raise: another attempt owns the job


def test_start_failure_raises_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pj, "get_engine", lambda: SimpleNamespace(dispose=lambda close: None))
    monkeypatch.setattr(pj, "get_sessionmaker", lambda: _FakeSessionFactory(fail_on_begin=True))
    with pytest.raises(JobFailedError, match="^TRANSIENT_ERROR$") as caught:
        pj.run_processing_job(str(uuid.uuid4()))
    assert caught.value.__suppress_context__


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_heartbeat_reader_beats_at_most_once_per_interval() -> None:
    clock, beats = _Clock(), []
    reader = HeartbeatReader(
        BytesIO(b"abcdef"), lambda: beats.append(clock.now), interval=30, clock=clock
    )
    assert reader.read(2) == b"ab"  # t=0: no beat yet
    clock.now = 29.9
    assert reader.read(2) == b"cd"
    clock.now = 30.0
    assert reader.read(1) == b"e"
    clock.now = 45.0
    assert reader.read() == b"f"
    clock.now = 61.0
    assert reader.read() == b""
    assert beats == [30.0, 61.0]


def test_heartbeat_reader_propagates_a_lost_job() -> None:
    clock = _Clock()

    def lost() -> None:
        raise JobLostError()

    reader = HeartbeatReader(BytesIO(b"x"), lost, interval=1, clock=clock)
    clock.now = 2
    with pytest.raises(JobLostError):
        reader.read()


def test_enqueue_job_options_and_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    marked: list[uuid.UUID] = []

    def fake_enqueue(queue: Any, func: Any, **kwargs: Any) -> str:
        captured.update(kwargs, queue=queue.name, func=func)
        return "rq-job"

    monkeypatch.setattr(pj, "enqueue", fake_enqueue)
    monkeypatch.setattr(job_service, "mark_enqueued", lambda _s, job_id: marked.append(job_id))
    job = _job()
    job.request_id = "req-synthetic-1"
    assert pj.enqueue_job(_FakeSessionFactory(), Redis(), job) == "rq-job"  # type: ignore[arg-type]

    assert captured["queue"] == DEFAULT_QUEUE and captured["func"] is pj.run_processing_job
    assert captured["args"] == (str(job.id),)
    assert captured["meta"] == {"request_id": "req-synthetic-1"}
    prefix, suffix = captured["job_id"].rsplit("-", 1)
    assert prefix == f"pj-{job.id}" and len(suffix) == 8
    assert captured["timeout"] == pj.IMPORT_JOB_TIMEOUT_S
    assert (captured["result_ttl"], captured["failure_ttl"]) == (0, pj.FAILURE_TTL_S)
    assert marked == [job.id]


def test_log_allowlist_has_the_job_fields() -> None:
    assert {
        "processing_job_id",
        "job_type",
        "import_batch_id",
        "attempt",
        "count",
        "records_total",
        "records_accepted",
        "records_duplicate",
        "records_rejected",
    } <= set(ALLOWED_EXTRA_FIELDS)
