"""processing_jobs: transitions, fencing, races, stale recovery, constraints (plan M2-05a1).

Synthetic data only. Every "row afterwards" check re-reads the row with populate_existing, so it
can't pass on a stale instance. Negative DB cases assert SQLSTATE and constraint name.
"""

import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from app.core.errors import AppError, ErrorCode
from app.models import DataSource, ImportBatch, JobStatus, ProcessingJob, Project
from app.services import jobs
from app.services.jobs import JobErrorCode
from tests.integration.helpers import (
    CHECK,
    FOREIGN_KEY,
    Factory,
    _batch,
    _expect_violation,
    _hex32,
    _project,
    _source,
)

STATE_FIELDS = (
    "status",
    "attempts",
    "error_code",
    "progress_done",
    "progress_total",
    "enqueued_at",
    "started_at",
    "heartbeat_at",
    "finished_at",
    "updated_at",
)


def reload(session: Session, job_id: uuid.UUID) -> ProcessingJob:
    stmt = select(ProcessingJob).where(ProcessingJob.id == job_id)
    return session.execute(stmt.execution_options(populate_existing=True)).scalar_one()


def state(session: Session, job_id: uuid.UUID) -> dict[str, Any]:
    job = reload(session, job_id)
    return {name: getattr(job, name) for name in STATE_FIELDS}


_SHIFT = {
    column: text(
        f"UPDATE processing_jobs SET {column} = clock_timestamp() - make_interval(mins => :m)"  # noqa: S608 - fixed column names
        " WHERE id = :id"
    )
    for column in ("heartbeat_at", "enqueued_at", "created_at")
}


def shift(session: Session, job_id: uuid.UUID, column: str, minutes: int) -> None:
    """Move a timestamp ``minutes`` into the past (database clock)."""
    session.execute(_SHIFT[column], {"m": minutes, "id": job_id})


def new_batch(session: Session, source: DataSource) -> ImportBatch:
    b = _batch(source)
    session.add(b)
    session.flush()
    return b


def new_job(session: Session, source: DataSource) -> ProcessingJob:
    return jobs.create_import_job(session, new_batch(session, source))


def running(session: Session, source: DataSource) -> ProcessingJob:
    job = new_job(session, source)
    started = jobs.start_job(session, job.id)
    assert started is not None
    return started


def in_state(session: Session, source: DataSource, status: JobStatus) -> ProcessingJob:
    if status is JobStatus.QUEUED:
        return new_job(session, source)
    job = running(session, source)
    if status is JobStatus.SUCCEEDED:
        assert jobs.succeed(session, job.id, 1) is not None
    elif status is JobStatus.FAILED:
        assert jobs.fail(session, job.id, 1, JobErrorCode.INTERNAL_ERROR) is not None
    return reload(session, job.id)


# --- creation ---------------------------------------------------------------------------------


def test_create_defaults(db_session: Session, batch: ImportBatch) -> None:
    job = jobs.create_import_job(db_session, batch, request_id="req-1")
    row = reload(db_session, job.id)
    assert (row.status, row.attempts, row.max_attempts, row.progress_done) == ("queued", 0, 3, 0)
    assert row.job_type == "import" and row.import_batch_id == batch.id
    assert row.project_id == batch.project_id and row.request_id == "req-1"
    assert row.enqueued_at is None and row.started_at is None and row.error_code is None


def test_invalid_request_id_is_dropped(db_session: Session, batch: ImportBatch) -> None:
    job = jobs.create_import_job(db_session, batch, request_id="bad id\nwith text")
    assert reload(db_session, job.id).request_id is None


def test_second_job_for_a_batch_is_a_conflict(db_session: Session, batch: ImportBatch) -> None:
    jobs.create_import_job(db_session, batch)
    with pytest.raises(AppError) as exc_info:
        jobs.create_import_job(db_session, batch)
    assert exc_info.value.code == ErrorCode.CONFLICT
    assert exc_info.value.details[0]["field"] == "processing job"
    count = db_session.scalar(text("SELECT count(*) FROM processing_jobs"))
    assert count == 1


def test_finalized_batch_gets_no_job(db_session: Session, batch: ImportBatch) -> None:
    from app.services.imports import finalize_batch

    finalize_batch(db_session, batch.id)
    with pytest.raises(AppError) as exc_info:
        jobs.create_import_job(db_session, batch)
    assert exc_info.value.code == ErrorCode.CONFLICT
    assert exc_info.value.details[0]["reason"] == "already finalized"
    assert db_session.scalar(text("SELECT count(*) FROM processing_jobs")) == 0


# --- transition table -------------------------------------------------------------------------

Op = Callable[[Session, uuid.UUID, int], bool]

OPS: dict[str, Op] = {
    "start": lambda s, i, a: jobs.start_job(s, i) is not None,
    "heartbeat": lambda s, i, a: jobs.heartbeat(s, i, a, 5),
    "succeed": lambda s, i, a: jobs.succeed(s, i, a) is not None,
    "fail": lambda s, i, a: jobs.fail(s, i, a, JobErrorCode.INTERNAL_ERROR) is not None,
    "requeue_or_fail": lambda s, i, a: (
        jobs.requeue_or_fail(s, i, a, JobErrorCode.TRANSIENT_ERROR) is not None
    ),
}

# (operation, from) -> status afterwards; missing pairs must change nothing.
ALLOWED = {
    ("start", JobStatus.QUEUED): "running",
    ("heartbeat", JobStatus.RUNNING): "running",
    ("succeed", JobStatus.RUNNING): "succeeded",
    ("fail", JobStatus.RUNNING): "failed",
    ("requeue_or_fail", JobStatus.RUNNING): "queued",
}


@pytest.mark.parametrize("from_status", list(JobStatus))
@pytest.mark.parametrize("op", list(OPS))
def test_transition_table(
    db_session: Session, source: DataSource, op: str, from_status: JobStatus
) -> None:
    job = in_state(db_session, source, from_status)
    before = state(db_session, job.id)
    attempt = max(before["attempts"], 1)

    changed = OPS[op](db_session, job.id, attempt)

    after = state(db_session, job.id)
    expected = ALLOWED.get((op, from_status))
    if expected is None:
        assert changed is False
        assert after == before
    else:
        assert changed is True
        assert after["status"] == expected


def test_transitions_write_expected_fields(db_session: Session, source: DataSource) -> None:
    job = running(db_session, source)
    assert jobs.set_progress_total(db_session, job.id, 1, 10)
    assert jobs.heartbeat(db_session, job.id, 1, 7)
    row = reload(db_session, job.id)
    assert (row.progress_done, row.progress_total) == (7, 10)

    done = jobs.succeed(db_session, job.id, 1)
    assert done is not None and done.finished_at is not None and done.error_code is None

    other = running(db_session, source)
    failed = jobs.fail(db_session, other.id, 1, "INVALID_JSON")
    assert failed is not None
    assert (failed.status, failed.error_code) == ("failed", "INVALID_JSON")
    assert failed.finished_at is not None


def test_start_refreshes_a_loaded_instance(db_session: Session, batch: ImportBatch) -> None:
    job = jobs.create_import_job(db_session, batch)
    started = jobs.start_job(db_session, job.id)
    assert started is job  # same identity, refreshed in place
    assert job.status == "running" and job.attempts == 1
    assert job.heartbeat_at is not None and job.started_at is not None
    assert job.progress_done == 0 and job.error_code is None


def test_start_resets_progress_and_code_on_retry(db_session: Session, source: DataSource) -> None:
    job = running(db_session, source)
    jobs.heartbeat(db_session, job.id, 1, 42)
    jobs.requeue_or_fail(db_session, job.id, 1, JobErrorCode.TRANSIENT_ERROR)
    again = jobs.start_job(db_session, job.id)
    assert again is not None
    assert (again.attempts, again.progress_done, again.error_code) == (2, 0, None)


def test_requeue_then_final_failure(db_session: Session, source: DataSource) -> None:
    job = running(db_session, source)
    requeued = jobs.requeue_or_fail(db_session, job.id, 1, JobErrorCode.TRANSIENT_ERROR)
    assert requeued is not None
    assert (requeued.status, requeued.error_code) == ("queued", "TRANSIENT_ERROR")
    assert requeued.enqueued_at is not None and requeued.finished_at is None

    for attempt in (2, 3):
        assert jobs.start_job(db_session, job.id) is not None
        last = jobs.requeue_or_fail(db_session, job.id, attempt, JobErrorCode.TRANSIENT_ERROR)
        assert last is not None
    row = reload(db_session, job.id)
    assert (row.status, row.attempts, row.error_code) == ("failed", 3, "TRANSIENT_ERROR")
    assert row.finished_at is not None
    assert jobs.start_job(db_session, job.id) is None


def test_invalid_codes_and_counts_are_refused_before_sql(
    db_session: Session, source: DataSource
) -> None:
    job = running(db_session, source)
    before = state(db_session, job.id)
    with pytest.raises(ValueError):
        jobs.fail(db_session, job.id, 1, "boom: /some/path")
    with pytest.raises(ValueError):
        jobs.requeue_or_fail(db_session, job.id, 1, "lower")
    with pytest.raises(ValueError):
        jobs.heartbeat(db_session, job.id, 1, -1)
    with pytest.raises(ValueError):
        jobs.set_progress_total(db_session, job.id, 1, -1)
    assert state(db_session, job.id) == before


# --- fencing ----------------------------------------------------------------------------------


def test_a_stale_worker_cannot_touch_the_next_attempt(
    db_session: Session, source: DataSource
) -> None:
    job = running(db_session, source)  # worker A, attempt 1
    shift(db_session, job.id, "heartbeat_at", 6)
    assert [j.id for j in jobs.recover_stale_jobs(db_session)] == [job.id]
    b = jobs.start_job(db_session, job.id)  # worker B, attempt 2
    assert b is not None and b.attempts == 2
    before = state(db_session, job.id)

    assert jobs.heartbeat(db_session, job.id, 1, 99) is False
    assert jobs.set_progress_total(db_session, job.id, 1, 99) is False
    assert jobs.succeed(db_session, job.id, 1) is None
    assert jobs.fail(db_session, job.id, 1, JobErrorCode.INTERNAL_ERROR) is None
    assert jobs.requeue_or_fail(db_session, job.id, 1, JobErrorCode.TRANSIENT_ERROR) is None
    assert state(db_session, job.id) == before

    assert jobs.heartbeat(db_session, job.id, 2, 1) is True  # B still owns it


def test_heartbeat_after_requeue_returns_false(db_session: Session, source: DataSource) -> None:
    job = running(db_session, source)
    shift(db_session, job.id, "heartbeat_at", 6)
    jobs.recover_stale_jobs(db_session)
    assert jobs.heartbeat(db_session, job.id, 1, 3) is False


# --- stale recovery ---------------------------------------------------------------------------


def test_recover_stale_jobs(db_session: Session, source: DataSource) -> None:
    lost = running(db_session, source)
    shift(db_session, lost.id, "heartbeat_at", 6)
    alive = running(db_session, source)
    shift(db_session, alive.id, "heartbeat_at", 4)

    exhausted = running(db_session, source)
    db_session.execute(
        update(ProcessingJob).where(ProcessingJob.id == exhausted.id).values(max_attempts=1)
    )
    shift(db_session, exhausted.id, "heartbeat_at", 6)

    claimed_long_ago = new_job(db_session, source)
    db_session.execute(
        text("UPDATE processing_jobs SET enqueued_at = clock_timestamp() WHERE id = :id"),
        {"id": claimed_long_ago.id},
    )
    shift(db_session, claimed_long_ago.id, "enqueued_at", 11)
    claimed_recently = new_job(db_session, source)
    db_session.execute(
        text("UPDATE processing_jobs SET enqueued_at = clock_timestamp() WHERE id = :id"),
        {"id": claimed_recently.id},
    )
    shift(db_session, claimed_recently.id, "enqueued_at", 9)
    never_claimed_old = new_job(db_session, source)
    shift(db_session, never_claimed_old.id, "created_at", 11)
    never_claimed_new = new_job(db_session, source)

    done = in_state(db_session, source, JobStatus.SUCCEEDED)
    failed = in_state(db_session, source, JobStatus.FAILED)
    for terminal in (done, failed):
        shift(db_session, terminal.id, "heartbeat_at", 60)
    terminal_before = {j.id: state(db_session, j.id) for j in (done, failed)}
    old_claim = reload(db_session, claimed_long_ago.id).enqueued_at

    returned = {j.id for j in jobs.recover_stale_jobs(db_session)}

    assert returned == {lost.id, claimed_long_ago.id, never_claimed_old.id}
    lost_row = reload(db_session, lost.id)
    assert (lost_row.status, lost_row.error_code) == ("queued", "WORKER_LOST")
    assert lost_row.finished_at is None
    ex_row = reload(db_session, exhausted.id)
    assert (ex_row.status, ex_row.error_code) == ("failed", "WORKER_LOST")
    assert ex_row.finished_at is not None
    assert reload(db_session, alive.id).status == "running"
    new_claim = reload(db_session, claimed_long_ago.id).enqueued_at
    assert old_claim is not None and new_claim is not None and new_claim > old_claim
    assert reload(db_session, never_claimed_old.id).enqueued_at is not None
    assert reload(db_session, never_claimed_new.id).enqueued_at is None
    assert reload(db_session, claimed_recently.id).status == "queued"
    for job_id, before in terminal_before.items():
        assert state(db_session, job_id) == before

    assert jobs.recover_stale_jobs(db_session) == []  # claimed: a second sweep returns none


# --- constraints ------------------------------------------------------------------------------


def _set(session: Session, job_id: uuid.UUID, **values: Any) -> Callable[[], object]:
    return lambda: session.execute(
        update(ProcessingJob).where(ProcessingJob.id == job_id).values(**values)
    )


@pytest.mark.parametrize(
    ("from_status", "values", "constraint"),
    [
        (JobStatus.QUEUED, {"import_batch_id": None}, "ck_processing_jobs_import_target"),
        (JobStatus.RUNNING, {"error_code": "lower case"}, "ck_processing_jobs_error_code"),
        (JobStatus.RUNNING, {"status": "succeeded"}, "ck_processing_jobs_finished"),
        (JobStatus.RUNNING, {"heartbeat_at": None}, "ck_processing_jobs_running_fields"),
        (JobStatus.RUNNING, {"attempts": 4}, "ck_processing_jobs_attempts"),
        (JobStatus.QUEUED, {"attempts": 3}, "ck_processing_jobs_queued_can_start"),
        (
            JobStatus.QUEUED,
            {"status": "running", "started_at": text("now()"), "heartbeat_at": text("now()")},
            "ck_processing_jobs_started_attempt",
        ),
        (JobStatus.SUCCEEDED, {"status": "failed"}, "ck_processing_jobs_failed_has_code"),
        (JobStatus.FAILED, {"status": "succeeded"}, "ck_processing_jobs_succeeded_no_code"),
        (JobStatus.QUEUED, {"progress_done": -1}, "ck_processing_jobs_progress"),
        (
            JobStatus.QUEUED,
            {"job_type": "export", "import_batch_id": None},
            "ck_processing_jobs_job_type",
        ),
        (JobStatus.RUNNING, {"status": "paused"}, "ck_processing_jobs_status"),
    ],
)
def test_checks(
    db_session: Session,
    source: DataSource,
    from_status: JobStatus,
    values: dict[str, Any],
    constraint: str,
) -> None:
    job = in_state(db_session, source, from_status)
    _expect_violation(db_session, CHECK, constraint, _set(db_session, job.id, **values))


def test_batch_of_another_project_is_refused(
    db_session: Session, source: DataSource, project: Project
) -> None:
    other = Project(slug=f"proj-{_hex32()[:8]}", name="Other", default_language="bn")
    db_session.add(other)
    db_session.flush()
    other_source = _source(other)
    db_session.add(other_source)
    db_session.flush()
    foreign_batch = new_batch(db_session, other_source)
    job = new_job(db_session, source)
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_processing_jobs_import_batch_project",
        _set(db_session, job.id, import_batch_id=foreign_batch.id),
    )


# --- real commits: clock and races ------------------------------------------------------------


def _committed_job(sm: Factory) -> uuid.UUID:
    ids = _project(sm)
    with sm.begin() as session:
        batch = session.get(ImportBatch, ids.batch_id)
        assert batch is not None
        return jobs.create_import_job(session, batch).id


def _wait_until_blocked(sm: Factory) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with sm() as session:
            waiting = session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
        if waiting:
            return
        time.sleep(0.02)
    raise AssertionError("the second session never waited for the row lock")


def test_heartbeats_use_statement_time(committed_sessionmaker: Factory) -> None:
    """Decision 3: inside one transaction, now() stands still but clock_timestamp() moves."""
    sm = committed_sessionmaker
    job_id = _committed_job(sm)
    with sm.begin() as session:
        started = jobs.start_job(session, job_id)
        assert started is not None
        first_updated = started.updated_at
    with sm.begin() as session:
        tx_start = session.scalar(text("SELECT now()"))
        assert jobs.heartbeat(session, job_id, 1, 1)
        first = reload(session, job_id).heartbeat_at
        session.execute(text("SELECT pg_sleep(0.05)"))
        assert jobs.heartbeat(session, job_id, 1, 2)
        second = reload(session, job_id).heartbeat_at
        assert reload(session, job_id).updated_at > first_updated
    assert tx_start is not None and first is not None and second is not None
    assert tx_start < first < second


def test_two_starts_race_and_one_wins(committed_sessionmaker: Factory) -> None:
    sm = committed_sessionmaker
    job_id = _committed_job(sm)
    results: list[ProcessingJob | None] = []
    errors: list[BaseException] = []

    def second() -> None:
        try:
            with sm.begin() as session:
                results.append(jobs.start_job(session, job_id))
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            errors.append(exc)

    with sm.begin() as session_a:
        assert jobs.start_job(session_a, job_id) is not None
        thread = threading.Thread(target=second, daemon=True)
        thread.start()
        _wait_until_blocked(sm)
    thread.join(timeout=20)
    assert not thread.is_alive() and not errors
    assert results == [None]
    with sm() as session:
        assert reload(session, job_id).attempts == 1


def test_sweep_skips_a_job_whose_heartbeat_is_in_flight(committed_sessionmaker: Factory) -> None:
    """The sweep doesn't wait for or override a worker that is writing a heartbeat right now."""
    sm = committed_sessionmaker
    job_id = _committed_job(sm)
    with sm.begin() as session:
        assert jobs.start_job(session, job_id) is not None
        shift(session, job_id, "heartbeat_at", 6)

    with sm.begin() as worker:
        assert jobs.heartbeat(worker, job_id, 1, 10)  # holds the row lock, not yet committed
        with sm.begin() as sweeper:
            assert jobs.recover_stale_jobs(sweeper) == []  # skipped, no waiting
    with sm() as session:
        row = reload(session, job_id)
        assert (row.status, row.progress_done) == ("running", 10)
    with sm.begin() as sweeper:
        assert jobs.recover_stale_jobs(sweeper) == []  # fresh heartbeat: not stale


def test_two_sweeps_never_return_the_same_job(committed_sessionmaker: Factory) -> None:
    sm = committed_sessionmaker
    job_id = _committed_job(sm)
    with sm.begin() as session:
        shift(session, job_id, "created_at", 11)
    with sm.begin() as first:
        assert [j.id for j in jobs.recover_stale_jobs(first)] == [job_id]
        with sm.begin() as second:
            assert jobs.recover_stale_jobs(second) == []  # locked by the first: skipped
    with sm.begin() as third:
        assert jobs.recover_stale_jobs(third) == []  # claimed: not stale any more
