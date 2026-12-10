"""The import job end to end: storage → RQ burst worker → processing_jobs (plan M2-05a2).

Synthetic data only. Real commits (``committed_sessionmaker``), a real Redis queue, and
``LocalStorage`` under ``tmp_path`` in place of the configured storage. Times are shifted with
SQL ``clock_timestamp() - interval``, never by sleeping.
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import IO, Any

import pytest
from redis import Redis
from rq import Queue
from rq.job import Job
from sqlalchemy import select, text, update

from app.core.logging import JsonFormatter, configure_logging
from app.ingestion.parsers import count_jsonl_records, iter_records
from app.models import (
    DataSource,
    ImportBatch,
    ImportFormat,
    JobStatus,
    Post,
    ProcessingJob,
    Project,
    RawRecord,
)
from app.processing import import_job
from app.processing import jobs as pj
from app.processing.queues import DEFAULT_QUEUE, HEALTH_QUEUE
from app.services import imports as import_service
from app.services import jobs as job_service
from app.storage import LocalStorage, StorageError, StorageNotConfiguredError, new_key
from app.worker import CorrelatedSimpleWorker
from tests.integration.helpers import Factory, _batch, _count, _hex32, _source
from tests.support.apify_records import MIXED_TEXT
from tests.support.fixtures import SMALL_JSON, SMALL_JSONL, open_fixture


@dataclass(frozen=True)
class Setup:
    job_id: uuid.UUID
    batch_id: uuid.UUID
    key: str


@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalStorage:
    local = LocalStorage(tmp_path)
    monkeypatch.setattr(pj, "get_storage", lambda: local)
    return local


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


def _fixture_bytes(name: str) -> bytes:
    with open_fixture(name) as stream:
        return stream.read()


def _setup(
    sm: Factory,
    storage: LocalStorage,
    content: bytes | None,
    fmt: ImportFormat = ImportFormat.JSONL,
    *,
    stored_sha256: str | None = None,
) -> Setup:
    """Project, source, batch and a queued job; ``content`` None: the file is never stored."""
    key = new_key("imports")
    data = content if content is not None else b"[]"
    if content is not None:
        storage.put(key, BytesIO(content), max_bytes=1 << 30)
    with sm.begin() as session:
        project = Project(slug=f"proj-{_hex32()[:8]}", name="Synthetic", default_language="bn")
        session.add(project)
        session.flush()
        source: DataSource = _source(project)
        session.add(source)
        session.flush()
        batch = _batch(
            source,
            format=fmt,
            file_storage_key=key,
            file_sha256=stored_sha256 or hashlib.sha256(data).hexdigest(),
            file_byte_size=len(data),
        )
        session.add(batch)
        session.flush()
        job = job_service.create_import_job(session, batch, request_id="req-import-1")
        session.flush()
        return Setup(job.id, batch.id, key)


def _enqueue(sm: Factory, redis: Redis, job_id: uuid.UUID) -> Job:
    with sm() as session:
        job = session.get(ProcessingJob, job_id)
        assert job is not None
    return pj.enqueue_job(sm, redis, job)


def _work(redis: Redis, queue: str = DEFAULT_QUEUE) -> None:
    CorrelatedSimpleWorker([Queue(queue, connection=redis)], connection=redis).work(burst=True)


def _job(sm: Factory, job_id: uuid.UUID) -> ProcessingJob:
    with sm() as session:
        job = session.get(ProcessingJob, job_id, populate_existing=True)
        assert job is not None
        return job


def _batch_row(sm: Factory, batch_id: uuid.UUID) -> ImportBatch:
    with sm() as session:
        batch = session.get(ImportBatch, batch_id, populate_existing=True)
        assert batch is not None
        return batch


def _raw_count(sm: Factory, batch_id: uuid.UUID) -> int:
    with sm() as session:
        stmt = select(RawRecord.id).where(RawRecord.import_batch_id == batch_id)
        return len(session.scalars(stmt).all())


def _sql(sm: Factory, statement: str, **params: Any) -> None:
    with sm.begin() as session:
        session.execute(text(statement), params)


def _make_running_and_stale(sm: Factory, job_id: uuid.UUID, *, attempts: int = 1) -> None:
    _sql(
        sm,
        "UPDATE processing_jobs SET status = 'running', attempts = :attempts,"
        " started_at = clock_timestamp() - interval '7 minutes',"
        " heartbeat_at = clock_timestamp() - interval '6 minutes' WHERE id = :id",
        id=job_id,
        attempts=attempts,
    )


def _succeeded(job: ProcessingJob, *, attempts: int, total: int) -> None:
    assert (job.status, job.error_code, job.attempts) == (JobStatus.SUCCEEDED, None, attempts)
    assert job.progress_total == job.progress_done == total
    assert job.finished_at is not None


def _failed(job: ProcessingJob, code: str, *, attempts: int = 1) -> None:
    assert (job.status, job.error_code, job.attempts) == (JobStatus.FAILED, code, attempts)


@pytest.mark.parametrize(
    ("name", "fmt"), [(SMALL_JSON, ImportFormat.JSON), (SMALL_JSONL, ImportFormat.JSONL)]
)
def test_import_job_succeeds(
    committed_sessionmaker: Factory,
    redis_client: Redis,
    storage: LocalStorage,
    name: str,
    fmt: ImportFormat,
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(name), fmt)
    _enqueue(sm, redis_client, s.job_id)
    assert _job(sm, s.job_id).enqueued_at is not None
    _work(redis_client)

    _succeeded(_job(sm, s.job_id), attempts=1, total=6)
    batch = _batch_row(sm, s.batch_id)
    assert batch.completed_at is not None
    assert (batch.records_total, batch.records_accepted) == (6, 6)
    assert (batch.records_duplicate, batch.records_rejected) == (0, 0)
    assert _count(sm, Post) == 6


def test_empty_file_succeeds_with_zero_progress(
    committed_sessionmaker: Factory, redis_client: Redis, storage: LocalStorage
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, b"")
    _enqueue(sm, redis_client, s.job_id)
    _work(redis_client)
    _succeeded(_job(sm, s.job_id), attempts=1, total=0)
    assert _batch_row(sm, s.batch_id).records_total == 0


def test_a_second_delivery_does_nothing(
    committed_sessionmaker: Factory, redis_client: Redis, storage: LocalStorage
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    _enqueue(sm, redis_client, s.job_id)
    _enqueue(sm, redis_client, s.job_id)
    _work(redis_client)
    _succeeded(_job(sm, s.job_id), attempts=1, total=6)
    assert _raw_count(sm, s.batch_id) == 6


def test_a_lost_worker_is_recovered_without_duplicates(
    committed_sessionmaker: Factory, redis_client: Redis, storage: LocalStorage
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    with sm.begin() as session:
        assert job_service.start_job(session, s.job_id) is not None

    def crash_on_second_chunk(_session: Any, stored: int) -> None:
        if stored > 2:
            raise RuntimeError("synthetic crash")

    with pytest.raises(RuntimeError), open_fixture(SMALL_JSONL) as stream:
        import_service.run_import(
            sm,
            s.batch_id,
            iter_records(stream, ImportFormat.JSONL),
            on_chunk=crash_on_second_chunk,
            max_records=2,
        )
    assert _raw_count(sm, s.batch_id) == 2  # the first chunk committed
    _make_running_and_stale(sm, s.job_id)

    assert pj.sweep_stale_jobs(redis_client) == 1
    requeued = _job(sm, s.job_id)
    assert (requeued.status, requeued.error_code) == (JobStatus.QUEUED, "WORKER_LOST")
    _work(redis_client)

    _succeeded(_job(sm, s.job_id), attempts=2, total=6)
    assert _raw_count(sm, s.batch_id) == 6
    assert _count(sm, Post) == 6


def test_a_run_that_stored_everything_but_did_not_finalize_completes(
    committed_sessionmaker: Factory, redis_client: Redis, storage: LocalStorage
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    with sm.begin() as session:
        assert job_service.start_job(session, s.job_id) is not None

    def crash(_session: Any) -> None:
        raise RuntimeError("synthetic crash before succeed")

    with pytest.raises(RuntimeError), open_fixture(SMALL_JSONL) as stream:
        import_service.run_import(
            sm,
            s.batch_id,
            iter_records(stream, ImportFormat.JSONL),
            on_finalize=crash,
        )
    assert _raw_count(sm, s.batch_id) == 6
    assert _batch_row(sm, s.batch_id).completed_at is None  # the hook's error rolled it back

    _make_running_and_stale(sm, s.job_id)
    assert pj.sweep_stale_jobs(redis_client) == 1
    _work(redis_client)
    _succeeded(_job(sm, s.job_id), attempts=2, total=6)
    assert _batch_row(sm, s.batch_id).completed_at is not None


def test_exhausted_attempts_end_failed_and_are_not_enqueued(
    committed_sessionmaker: Factory, redis_client: Redis, storage: LocalStorage
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    _make_running_and_stale(sm, s.job_id, attempts=3)
    assert pj.sweep_stale_jobs(redis_client) == 0
    _failed(_job(sm, s.job_id), "WORKER_LOST", attempts=3)
    assert Queue(DEFAULT_QUEUE, connection=redis_client).count == 0


def _corrupt(storage_root: Path, key: str) -> None:
    kind, name = key.split("/")
    path = storage_root / kind / name[:2] / name
    path.chmod(0o600)
    path.write_bytes(b'{"postId": "9000000000000999"}\n')


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("corrupted", "FILE_INTEGRITY_ERROR"),
        ("malformed", "INVALID_JSON"),
        ("missing", "FILE_MISSING"),
    ],
)
def test_permanent_file_errors_fail_without_writing(
    committed_sessionmaker: Factory,
    redis_client: Redis,
    storage: LocalStorage,
    tmp_path: Path,
    case: str,
    code: str,
) -> None:
    sm = committed_sessionmaker
    if case == "malformed":
        content = b'[{"postId": "9000000000000001"}, {"postId": '
        s = _setup(sm, storage, content, ImportFormat.JSON)
    elif case == "missing":
        s = _setup(sm, storage, None)
    else:
        s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
        _corrupt(tmp_path, s.key)
    _enqueue(sm, redis_client, s.job_id)
    _work(redis_client)

    job = _job(sm, s.job_id)
    _failed(job, code)
    assert job.finished_at is not None
    assert _raw_count(sm, s.batch_id) == 0
    assert _batch_row(sm, s.batch_id).completed_at is None
    # A permanent failure returns normally: nothing is left in RQ's failed registry.
    assert Queue(DEFAULT_QUEUE, connection=redis_client).failed_job_registry.count == 0


def _open_failing_once(
    storage: LocalStorage, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    real_open = storage.open
    calls = {"n": 0}

    def flaky_open(key: str) -> IO[bytes]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise error
        return real_open(key)

    monkeypatch.setattr(storage, "open", flaky_open)


def test_a_transient_error_is_retried_at_once(
    committed_sessionmaker: Factory,
    redis_client: Redis,
    storage: LocalStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    _open_failing_once(storage, monkeypatch, StorageError("synthetic"))
    _enqueue(sm, redis_client, s.job_id)
    _work(redis_client)  # the burst worker also takes the delivery enqueued by the retry

    _succeeded(_job(sm, s.job_id), attempts=2, total=6)
    assert _raw_count(sm, s.batch_id) == 6


def test_a_permanent_storage_error_is_not_retried(
    committed_sessionmaker: Factory,
    redis_client: Redis,
    storage: LocalStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    _open_failing_once(storage, monkeypatch, StorageNotConfiguredError())
    _enqueue(sm, redis_client, s.job_id)
    _work(redis_client)
    _failed(_job(sm, s.job_id), "INTERNAL_ERROR")
    assert Queue(DEFAULT_QUEUE, connection=redis_client).failed_job_registry.count == 1


def _take_over(sm: Factory, job_id: uuid.UUID) -> None:
    """Another attempt owns the job now (as after a requeue and a new start)."""
    with sm.begin() as session:
        session.execute(
            update(ProcessingJob)
            .where(ProcessingJob.id == job_id)
            .values(attempts=ProcessingJob.attempts + 1)
        )


@pytest.mark.parametrize("when", ["before_progress_total", "before_first_chunk"])
def test_a_taken_over_attempt_changes_nothing(
    committed_sessionmaker: Factory,
    redis_client: Redis,
    storage: LocalStorage,
    monkeypatch: pytest.MonkeyPatch,
    when: str,
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    if when == "before_progress_total":
        real_count = count_jsonl_records

        def count_then_take_over(stream: Any) -> int:
            total = real_count(stream)
            _take_over(sm, s.job_id)
            return total

        monkeypatch.setattr(import_job, "count_jsonl_records", count_then_take_over)
    else:
        real_run = import_service.run_import

        def take_over_then_run(*args: Any, **kwargs: Any) -> None:
            _take_over(sm, s.job_id)
            real_run(*args, **kwargs)

        monkeypatch.setattr(import_job, "run_import", take_over_then_run)
    _enqueue(sm, redis_client, s.job_id)
    _work(redis_client)

    job = _job(sm, s.job_id)
    assert (job.status, job.attempts, job.error_code) == (JobStatus.RUNNING, 2, None)
    # Written before the takeover only: the pre-pass total in the second case.
    assert job.progress_total == (None if when == "before_progress_total" else 6)
    assert job.progress_done == 0
    assert _raw_count(sm, s.batch_id) == 0  # the chunk rolled back
    assert _batch_row(sm, s.batch_id).completed_at is None


def test_finalize_and_succeed_commit_together(
    committed_sessionmaker: Factory,
    redis_client: Redis,
    storage: LocalStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    monkeypatch.setattr(job_service, "succeed", lambda *_args: None)
    _enqueue(sm, redis_client, s.job_id)
    _work(redis_client)
    assert _batch_row(sm, s.batch_id).completed_at is None
    assert _job(sm, s.job_id).status == JobStatus.RUNNING  # left for the sweep


def _age_unstarted(sm: Factory, job_id: uuid.UUID) -> None:
    _sql(
        sm,
        "UPDATE processing_jobs SET enqueued_at = clock_timestamp() - interval '11 minutes'"
        " WHERE id = :id",
        id=job_id,
    )


def test_the_default_worker_sweeps_on_startup(
    committed_sessionmaker: Factory, redis_client: Redis, storage: LocalStorage
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    _age_unstarted(sm, s.job_id)  # queued, never enqueued

    _work(redis_client, HEALTH_QUEUE)  # the health worker never sweeps
    assert _job(sm, s.job_id).status == JobStatus.QUEUED
    assert Queue(DEFAULT_QUEUE, connection=redis_client).count == 0

    queue = Queue(DEFAULT_QUEUE, connection=redis_client)
    assert pj.sweep_stale_jobs(redis_client) == 1  # the sweep keeps the stored request id
    (delivery,) = [Job.fetch(i, connection=redis_client) for i in queue.job_ids]
    assert delivery.meta["request_id"] == "req-import-1"
    queue.empty()  # type: ignore[no-untyped-call]
    _age_unstarted(sm, s.job_id)

    _work(redis_client)  # first maintenance run sweeps, then the burst takes the delivery
    _succeeded(_job(sm, s.job_id), attempts=1, total=6)


def test_one_failed_enqueue_does_not_stop_the_sweep(
    committed_sessionmaker: Factory,
    redis_client: Redis,
    storage: LocalStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm = committed_sessionmaker
    first = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    second = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))
    _age_unstarted(sm, first.job_id)
    _age_unstarted(sm, second.job_id)
    real_enqueue = pj.enqueue_job
    calls: list[uuid.UUID] = []

    def fail_first(session_factory: Factory, redis: Redis, job: ProcessingJob) -> Job:
        calls.append(job.id)
        if len(calls) == 1:
            raise ConnectionError("synthetic")
        return real_enqueue(session_factory, redis, job)

    monkeypatch.setattr(pj, "enqueue_job", fail_first)
    assert pj.sweep_stale_jobs(redis_client) == 2
    assert len(calls) == 2
    assert Queue(DEFAULT_QUEUE, connection=redis_client).count == 1


@pytest.mark.usefixtures("worker_logging")
@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_logs_and_stored_failures_carry_no_record_text(
    committed_sessionmaker: Factory,
    redis_client: Redis,
    storage: LocalStorage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
) -> None:
    sm = committed_sessionmaker
    s = _setup(sm, storage, _fixture_bytes(SMALL_JSONL))  # holds MIXED_TEXT
    if outcome == "failure":

        def leaky(*_args: Any, **_kwargs: Any) -> None:
            raise ValueError(f"synthetic failure with text {MIXED_TEXT}")

        monkeypatch.setattr(import_job, "run_import", leaky)
    rq_job = _enqueue(sm, redis_client, s.job_id)
    with caplog.at_level(logging.INFO):
        _work(redis_client)

    secrets = (MIXED_TEXT, s.key, s.key.split("/")[1], str(tmp_path))
    ours = [r for r in caplog.records if r.name.startswith("app.")]
    assert ours, "the job wrote no log lines"
    for record in caplog.records:
        for include_traceback in (False, True):  # test/production and development
            entry = json.loads(
                JsonFormatter("worker", include_traceback=include_traceback).format(record)
            )
            # Development may add a traceback (ADR 0003); every other field stays clean.
            entry.pop("traceback", None)
            line = json.dumps(entry, ensure_ascii=False)
            assert not any(secret in line for secret in secrets), record.name
    for record in ours:
        entry = json.loads(JsonFormatter("worker").format(record))
        assert entry["job_id"] == rq_job.id

    if outcome == "failure":
        _failed(_job(sm, s.job_id), "INTERNAL_ERROR")
        fetched = Job.fetch(rq_job.id, connection=redis_client)
        result = fetched.latest_result()
        assert result is not None and result.exc_string is not None
        assert "JobFailedError: INTERNAL_ERROR" in result.exc_string
        assert not any(secret in result.exc_string for secret in secrets)
        assert "ValueError" not in result.exc_string
    else:
        finished = [r for r in ours if r.getMessage() == "import finished"]
        assert len(finished) == 1
        entry = json.loads(JsonFormatter("worker").format(finished[0]))
        assert entry["records_total"] == 6 and entry["records_accepted"] == 6
        assert entry["processing_job_id"] == str(s.job_id)
