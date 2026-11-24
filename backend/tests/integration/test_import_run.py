"""``run_import`` under real commits (M2-04c; plan docs/plans/M2-04c-run-import.md).

Synthetic data only. ``committed_sessionmaker`` really commits and empties every table after
each test, so these cover what the rolled-back ``db_session`` can't: retry after a failure,
``on_chunk`` sharing the chunk's transaction and per-project serialization.
"""

import json
import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from psycopg import errors as pg_errors
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.ingestion.adapters import get_adapter
from app.ingestion.issues import FileErrorCode, ImportFileError, Issue, IssueCode, Severity
from app.ingestion.parsers import ParsedRecord
from app.models import DataSource, ImportBatch, Post, Project, RawRecord, RecordOutcome
from app.services.imports import (
    ImportBatchStateError,
    import_chunk,
    run_import,
)
from tests.integration.helpers import APPEND_ONLY, _batch, _hex32, _source
from tests.support.apify_records import DROP, _record

BAD_TEXT = ["not a string"]  # the adapter rejects the record but keeps its source ID
Factory = sessionmaker[Session]
STATE_ERROR = "the import batch does not exist or is already finalized"


@dataclass(frozen=True)
class Ids:
    project_id: uuid.UUID
    source_id: uuid.UUID
    batch_id: uuid.UUID


def _id(n: int) -> str:
    return f"90000000003{n:05d}"


def _rec(index: int, post_id: str, **overrides: Any) -> ParsedRecord:
    payload = _record(postId=post_id, **overrides)
    size = len(json.dumps(payload, ensure_ascii=False).encode())
    return ParsedRecord(index, index + 1, payload, None, size)


def _parser_rejected(index: int) -> ParsedRecord:
    return ParsedRecord(index, index + 1, None, Issue(IssueCode.INVALID_JSON, Severity.ERROR))


def _project(sm: Factory, **source_fields: Any) -> Ids:
    with sm.begin() as session:
        project = Project(slug=f"proj-{_hex32()[:8]}", name="Synthetic", default_language="bn")
        session.add(project)
        session.flush()
        source = _source(project, **source_fields)
        session.add(source)
        session.flush()
        batch = _batch(source)
        session.add(batch)
        session.flush()
        return Ids(project.id, source.id, batch.id)


def _another_batch(sm: Factory, ids: Ids, **fields: Any) -> uuid.UUID:
    with sm.begin() as session:
        source = session.get(DataSource, ids.source_id)
        assert source is not None
        batch = _batch(source, **fields)
        session.add(batch)
        session.flush()
        return batch.id


def _outcomes(sm: Factory, batch_id: uuid.UUID) -> list[tuple[int, str, bool | None]]:
    with sm() as session:
        rows = session.scalars(
            select(RawRecord)
            .where(RawRecord.import_batch_id == batch_id)
            .order_by(RawRecord.record_index)
        )
        return [(r.record_index, r.outcome, r.content_changed) for r in rows]


def _count(sm: Factory, model: type[Post] | type[RawRecord]) -> int:
    with sm() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def _batch_row(sm: Factory, batch_id: uuid.UUID) -> ImportBatch:
    with sm() as session:
        batch = session.get(ImportBatch, batch_id)
        assert batch is not None
        return batch


MIXED = [
    _rec(0, _id(1)),
    _rec(1, _id(2), text="second"),
    _rec(2, _id(1)),  # duplicate of record 0
    _rec(3, _id(3), text=BAD_TEXT),  # rejected by the adapter
    _parser_rejected(4),
    _rec(5, _id(4), user=DROP),  # accepted with a warning
]
EXPECTED = [
    (0, RecordOutcome.ACCEPTED, None),
    (1, RecordOutcome.ACCEPTED, None),
    (2, RecordOutcome.DUPLICATE, False),
    (3, RecordOutcome.REJECTED, None),
    (4, RecordOutcome.REJECTED, None),
    (5, RecordOutcome.ACCEPTED, None),
]


# --- a full run ---------------------------------------------------------------------------------


def test_full_run_over_several_chunks(committed_sessionmaker: Factory) -> None:
    sm = committed_sessionmaker
    ids = _project(sm)
    run_import(sm, ids.batch_id, iter(MIXED), max_records=2)

    assert _outcomes(sm, ids.batch_id) == EXPECTED
    batch = _batch_row(sm, ids.batch_id)
    assert (batch.records_total, batch.records_accepted) == (6, 3)
    assert (batch.records_duplicate, batch.records_rejected) == (1, 2)
    assert batch.issue_counts == {"invalid_type": 1, "invalid_json": 1, "missing_author": 1}
    assert batch.completed_at is not None
    assert _count(sm, Post) == 3
    with sm() as session:  # raw payloads equal the parsed input (rule 4)
        stored = {r.record_index: r.payload for r in session.scalars(select(RawRecord))}
    assert stored == {r.index: r.payload for r in MIXED}


def test_stored_raw_records_cannot_be_updated(committed_sessionmaker: Factory) -> None:
    sm = committed_sessionmaker
    ids = _project(sm)
    run_import(sm, ids.batch_id, [_rec(0, _id(1))])
    with pytest.raises(DBAPIError) as excinfo:
        with sm.begin() as session:
            session.execute(update(RawRecord).values(outcome=RecordOutcome.REJECTED))
    orig = excinfo.value.orig
    assert isinstance(orig, pg_errors.Error) and orig.sqlstate == APPEND_ONLY


def test_empty_file_is_finalized_with_zeros(committed_sessionmaker: Factory) -> None:
    sm = committed_sessionmaker
    ids = _project(sm)
    run_import(sm, ids.batch_id, [])
    batch = _batch_row(sm, ids.batch_id)
    assert (batch.records_total, batch.issue_counts) == (0, {})
    assert batch.completed_at is not None


def test_on_chunk_gets_the_running_stored_count(committed_sessionmaker: Factory) -> None:
    sm = committed_sessionmaker
    ids = _project(sm)
    seen: list[int] = []
    run_import(sm, ids.batch_id, MIXED, max_records=4, on_chunk=lambda _s, n: seen.append(n))
    assert seen == [4, 6]


def test_the_byte_limit_splits_chunks(committed_sessionmaker: Factory) -> None:
    sm = committed_sessionmaker
    ids = _project(sm)
    records = [_rec(i, _id(i)) for i in range(4)]
    seen: list[int] = []
    limit = records[0].byte_size * 2 + 1  # two records fit, three do not
    run_import(sm, ids.batch_id, records, max_bytes=limit, on_chunk=lambda _s, n: seen.append(n))
    assert seen == [2, 4]


# --- resuming ---------------------------------------------------------------------------------


def test_a_failed_run_resumes_to_the_same_result_as_a_clean_run(
    committed_sessionmaker: Factory,
) -> None:
    sm = committed_sessionmaker
    ids = _project(sm)
    calls: list[int] = []

    def fail_on_second_chunk(_session: Session, stored: int) -> None:
        calls.append(stored)
        if len(calls) == 2:
            raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError, match="simulated crash"):
        run_import(sm, ids.batch_id, MIXED, max_records=2, on_chunk=fail_on_second_chunk)

    # The first chunk is committed; the second was rolled back with on_chunk's transaction.
    assert [i for i, *_ in _outcomes(sm, ids.batch_id)] == [0, 1]
    assert _batch_row(sm, ids.batch_id).completed_at is None
    assert _count(sm, Post) == 2

    resumed: list[int] = []
    run_import(sm, ids.batch_id, MIXED, max_records=2, on_chunk=lambda _s, n: resumed.append(n))
    assert resumed == [4, 6]  # earlier runs count as stored
    assert _outcomes(sm, ids.batch_id) == EXPECTED
    assert _count(sm, RawRecord) == 6 and _count(sm, Post) == 3
    assert _batch_row(sm, ids.batch_id).records_total == 6

    clean = _project(sm)  # a second project: the same file in one uninterrupted run
    run_import(sm, clean.batch_id, MIXED, max_records=2)
    assert _outcomes(sm, clean.batch_id) == _outcomes(sm, ids.batch_id)


def test_a_finished_batch_is_refused_before_the_records_are_read(
    committed_sessionmaker: Factory,
) -> None:
    sm = committed_sessionmaker
    ids = _project(sm)
    run_import(sm, ids.batch_id, [_rec(0, _id(1))])
    started: list[bool] = []

    def records() -> Iterator[ParsedRecord]:
        started.append(True)
        yield _rec(1, _id(2))

    with pytest.raises(ImportBatchStateError) as excinfo:
        run_import(sm, ids.batch_id, records())
    assert str(excinfo.value) == STATE_ERROR and started == []
    assert _count(sm, RawRecord) == 1


def test_an_unknown_batch_is_refused(committed_sessionmaker: Factory) -> None:
    with pytest.raises(ImportBatchStateError) as excinfo:
        run_import(committed_sessionmaker, uuid.uuid7(), [_rec(0, _id(1))])
    assert str(excinfo.value) == STATE_ERROR


# --- the adapter ------------------------------------------------------------------------------


def test_unknown_adapter_is_unavailable(committed_sessionmaker: Factory) -> None:
    sm = committed_sessionmaker
    ids = _project(sm, adapter="synthetic.unknown")
    with pytest.raises(ImportFileError) as excinfo:
        run_import(sm, ids.batch_id, [_rec(0, _id(1))])
    assert str(excinfo.value) == FileErrorCode.ADAPTER_UNAVAILABLE
    assert _count(sm, RawRecord) == 0


def test_platform_mismatch_fails_an_empty_file_before_finalizing(
    committed_sessionmaker: Factory,
) -> None:
    sm = committed_sessionmaker
    ids = _project(sm, source_platform="synthetic_other")
    with pytest.raises(ImportFileError) as excinfo:
        run_import(sm, ids.batch_id, [])
    assert str(excinfo.value) == FileErrorCode.ADAPTER_MISMATCH
    assert _batch_row(sm, ids.batch_id).completed_at is None


def test_an_adapter_error_keeps_earlier_chunks_and_does_not_finalize(
    committed_sessionmaker: Factory,
) -> None:
    sm = committed_sessionmaker
    ids = _project(sm)
    broken = ParsedRecord(2, 3, None, None)  # neither a payload nor an issue
    with pytest.raises(Exception, match="neither a payload nor an issue"):
        run_import(sm, ids.batch_id, [_rec(0, _id(1)), _rec(1, _id(2)), broken], max_records=2)
    assert [i for i, *_ in _outcomes(sm, ids.batch_id)] == [0, 1]
    assert _batch_row(sm, ids.batch_id).completed_at is None


# --- concurrency ------------------------------------------------------------------------------


def test_the_database_uses_read_committed(committed_sessionmaker: Factory) -> None:
    # The project lock only works because each statement takes a fresh snapshot (ADR 0006).
    with committed_sessionmaker() as session:
        assert session.scalar(text("SHOW transaction_isolation")) == "read committed"


class _Threads:
    """Runs functions in threads and re-raises their exceptions in the test."""

    def __init__(self) -> None:
        self.errors: list[BaseException] = []
        self.threads: list[threading.Thread] = []

    def start(self, fn: Callable[[], None]) -> threading.Thread:
        def target() -> None:
            try:
                fn()
            except BaseException as exc:  # noqa: BLE001 - reported to the test
                self.errors.append(exc)

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        self.threads.append(thread)
        return thread

    def join(self) -> None:
        for thread in self.threads:
            thread.join(timeout=20)
            assert not thread.is_alive(), "a thread is stuck"
        if self.errors:
            raise self.errors[0]


def _waiting_for_lock(sm: Factory) -> int:
    with sm() as session:
        return (
            session.scalar(
                text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
            )
            or 0
        )


def test_imports_of_one_project_are_serialized_and_other_projects_are_not(
    committed_sessionmaker: Factory,
) -> None:
    sm = committed_sessionmaker
    first, other_project = _project(sm), _project(sm)
    second = _another_batch(sm, first)
    holding, release = threading.Event(), threading.Event()
    threads = _Threads()

    def hold_the_lock() -> None:
        with sm.begin() as session:
            batch = session.get(ImportBatch, first.batch_id)
            assert batch is not None
            import_chunk(
                session,
                batch=batch,
                adapter=get_adapter("apify.facebook_posts", 1),
                records=[_rec(0, _id(1))],
            )
            holding.set()  # the lock is held and the post is not committed yet
            assert release.wait(timeout=20)

    threads.start(hold_the_lock)
    assert holding.wait(timeout=10), "the first import never took the lock"
    blocked = threads.start(lambda: run_import(sm, second, [_rec(0, _id(1))]))
    for _ in range(100):  # bounded wait until the second import queues on the lock
        if _waiting_for_lock(sm):
            break
        blocked.join(timeout=0.05)
    assert _waiting_for_lock(sm) == 1 and blocked.is_alive()

    # Another project is not held up by it.
    run_import(sm, other_project.batch_id, [_rec(0, _id(1))])
    assert _batch_row(sm, other_project.batch_id).completed_at is not None

    release.set()
    threads.join()
    # The second import read the baseline after the first one's commit: a duplicate, no new post.
    assert _outcomes(sm, second) == [(0, RecordOutcome.DUPLICATE, False)]
    assert _count(sm, Post) == 2  # one per project


def test_overlapping_imports_create_one_post_per_key(committed_sessionmaker: Factory) -> None:
    sm = committed_sessionmaker
    first = _project(sm)
    second = _another_batch(sm, first)
    keys = list(range(300))
    forward = [_rec(i, _id(k)) for i, k in enumerate(keys)]
    backward = [_rec(i, _id(k)) for i, k in enumerate(reversed(keys))]
    start = threading.Barrier(2)
    threads = _Threads()

    def run(batch_id: uuid.UUID, records: list[ParsedRecord]) -> Callable[[], None]:
        def go() -> None:
            start.wait(timeout=10)
            run_import(sm, batch_id, records, max_records=3)

        return go

    threads.start(run(first.batch_id, forward))
    threads.start(run(second, backward))
    threads.join()

    outcomes = _outcomes(sm, first.batch_id) + _outcomes(sm, second)
    assert sum(o == RecordOutcome.ACCEPTED for _, o, _ in outcomes) == 300
    assert sum(o == RecordOutcome.DUPLICATE for _, o, _ in outcomes) == 300
    assert _count(sm, Post) == 300 and _count(sm, RawRecord) == 600
    with sm() as session:
        assert session.scalar(select(func.count(func.distinct(Post.source_record_id)))) == 300
