"""``finalize_batch`` and ``existing_record_indexes`` (M2-04b; docs/plans/M2-04b-finalize-batch.md).

Synthetic data only. Nothing here commits, so these run on the rolled-back ``db_session``.
"""

import uuid
from collections.abc import Sequence
from typing import Any

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from app.ingestion.adapters import get_adapter
from app.ingestion.issues import Issue, IssueCode, Severity
from app.ingestion.parsers import ParsedRecord
from app.models import DataSource, ImportBatch, Post, RawRecord
from app.repositories.raw_records import existing_record_indexes
from app.services.imports import ImportBatchStateError, finalize_batch, import_chunk
from tests.integration.helpers import _batch
from tests.integration.helpers import _record as _raw_row
from tests.support.apify_records import DROP, _record

ADAPTER = get_adapter("apify.facebook_posts", 1)
BAD_TEXT = ["not a string"]  # the adapter rejects the record but keeps its source ID
STATE_ERROR = "the import batch does not exist or is already finalized"
RESULT_FIELDS = {
    "records_total",
    "records_accepted",
    "records_duplicate",
    "records_rejected",
    "issue_counts",
    "completed_at",
}


def _id(n: int) -> str:
    return f"90000000002{n:05d}"


def _rec(index: int, post_id: str, **overrides: Any) -> ParsedRecord:
    payload = _record(postId=post_id, **overrides)
    return ParsedRecord(index=index, line_number=index + 1, payload=payload, issue=None)


def _parser_rejected(index: int) -> ParsedRecord:
    issue = Issue(IssueCode.INVALID_JSON, Severity.ERROR)
    return ParsedRecord(index=index, line_number=index + 1, payload=None, issue=issue)


def _new_batch(session: Session, source: DataSource) -> ImportBatch:
    b = _batch(source)
    session.add(b)
    session.flush()
    return b


def _import(session: Session, batch: ImportBatch, records: Sequence[ParsedRecord]) -> None:
    import_chunk(session, batch=batch, adapter=ADAPTER, records=records)


def _finalized(session: Session, batch: ImportBatch) -> ImportBatch:
    finalize_batch(session, batch.id)
    session.refresh(batch)  # the Core UPDATE leaves the loaded object stale
    return batch


def _count(session: Session, model: type[Post] | type[RawRecord]) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def _columns(session: Session, batch: ImportBatch) -> dict[str, Any]:
    session.refresh(batch)
    return {c.key: getattr(batch, c.key) for c in batch.__table__.columns}


# --- finalize_batch -----------------------------------------------------------------------------


def test_mixed_batch_results(db_session: Session, batch: ImportBatch) -> None:
    _import(
        db_session,
        batch,
        [
            _rec(0, _id(1)),
            _rec(1, _id(2), user=DROP),  # accepted with a warning
            _rec(2, _id(1)),  # duplicate
            _rec(3, _id(3), text=BAD_TEXT),  # rejected by the adapter
            _parser_rejected(4),  # rejected by the parser
        ],
    )
    done = _finalized(db_session, batch)
    assert (done.records_total, done.records_accepted) == (5, 2)
    assert (done.records_duplicate, done.records_rejected) == (1, 2)
    assert done.issue_counts == {"missing_author": 1, "invalid_type": 1, "invalid_json": 1}
    assert done.completed_at is not None


def test_empty_batch_gets_zero_counts_not_null(db_session: Session, batch: ImportBatch) -> None:
    done = _finalized(db_session, batch)
    assert (done.records_total, done.records_accepted) == (0, 0)
    assert (done.records_duplicate, done.records_rejected) == (0, 0)
    assert done.issue_counts == {}
    assert done.completed_at is not None


def test_records_without_issues_give_an_empty_object(
    db_session: Session, batch: ImportBatch
) -> None:
    _import(db_session, batch, [_rec(0, _id(1)), _rec(1, _id(2))])
    assert _finalized(db_session, batch).issue_counts == {}


def test_issue_counts_are_occurrences(db_session: Session, batch: ImportBatch) -> None:
    _import(
        db_session,
        batch,
        [
            _rec(0, _id(1), user=DROP),
            _rec(1, _id(2), user=DROP),  # the same code in a second record: counted twice
            _rec(2, _id(3), user=DROP, text=BAD_TEXT),  # two different codes in one record
        ],
    )
    done = _finalized(db_session, batch)
    assert done.issue_counts == {"missing_author": 3, "invalid_type": 1}
    assert (done.records_accepted, done.records_rejected) == (2, 1)


def test_a_code_repeated_inside_one_record_counts_each_time(
    db_session: Session, batch: ImportBatch
) -> None:
    issue = {"code": "invalid_type", "field": "media", "severity": "error"}
    db_session.add(_raw_row(batch, outcome="rejected", content_sha256=None, issues=[issue, issue]))
    db_session.flush()
    assert _finalized(db_session, batch).issue_counts == {"invalid_type": 2}


def test_other_batches_are_not_counted(db_session: Session, source: DataSource) -> None:
    first, second = _new_batch(db_session, source), _new_batch(db_session, source)
    _import(db_session, first, [_rec(0, _id(1), user=DROP), _rec(1, _id(2))])
    _import(db_session, second, [_rec(0, _id(3)), _parser_rejected(1), _parser_rejected(2)])
    done = _finalized(db_session, first)
    assert (done.records_total, done.records_accepted) == (2, 2)
    assert done.issue_counts == {"missing_author": 1}
    db_session.refresh(second)
    assert second.completed_at is None and second.records_total is None
    assert _finalized(db_session, second).issue_counts == {"invalid_json": 2}


def test_only_result_columns_change(db_session: Session, batch: ImportBatch) -> None:
    _import(db_session, batch, [_rec(0, _id(1))])
    before = _columns(db_session, batch)
    raw_rows, post_rows = _count(db_session, RawRecord), _count(db_session, Post)
    after = _columns(db_session, _finalized(db_session, batch))
    assert {k for k in before if before[k] != after[k]} == RESULT_FIELDS
    assert (_count(db_session, RawRecord), _count(db_session, Post)) == (raw_rows, post_rows)


def test_second_finalize_is_refused_and_changes_nothing(
    db_session: Session, batch: ImportBatch
) -> None:
    _import(db_session, batch, [_rec(0, _id(1))])
    first = _columns(db_session, _finalized(db_session, batch))
    with pytest.raises(ImportBatchStateError) as excinfo:
        finalize_batch(db_session, batch.id)
    assert str(excinfo.value) == STATE_ERROR
    assert _columns(db_session, batch) == first
    assert batch.completed_at == first["completed_at"]


def test_unknown_batch_is_refused(db_session: Session) -> None:
    unknown = uuid.uuid7()
    with pytest.raises(ImportBatchStateError) as excinfo:
        finalize_batch(db_session, unknown)
    assert str(excinfo.value) == STATE_ERROR


def test_import_chunk_refuses_a_finalized_batch(db_session: Session, batch: ImportBatch) -> None:
    _import(db_session, batch, [_rec(0, _id(1))])
    first = _columns(db_session, _finalized(db_session, batch))
    rows = (_count(db_session, RawRecord), _count(db_session, Post))
    with pytest.raises(ImportBatchStateError) as excinfo:
        _import(db_session, batch, [_rec(1, _id(2))])
    assert str(excinfo.value) == STATE_ERROR
    assert (_count(db_session, RawRecord), _count(db_session, Post)) == rows
    assert _columns(db_session, batch) == first


def test_import_chunk_sees_a_finalize_the_orm_object_does_not(
    db_session: Session, batch: ImportBatch
) -> None:
    assert batch.completed_at is None  # loaded, and about to go stale
    finalize_batch(db_session, batch.id)  # no refresh
    with pytest.raises(ImportBatchStateError):
        _import(db_session, batch, [_rec(0, _id(1))])


def test_import_chunk_refuses_an_unknown_batch(db_session: Session, source: DataSource) -> None:
    ghost = _batch(source, id=uuid.uuid7())  # never added to the session
    with pytest.raises(ImportBatchStateError) as excinfo:
        _import(db_session, ghost, [_rec(0, _id(1))])
    assert str(excinfo.value) == STATE_ERROR


def _statements(session: Session, batch_id: uuid.UUID) -> int:
    seen: list[str] = []
    connection = session.connection()

    def count(*args: Any) -> None:
        seen.append(str(args[2]))

    event.listen(connection, "before_cursor_execute", count)
    try:
        finalize_batch(session, batch_id)
    finally:
        event.remove(connection, "before_cursor_execute", count)
    return len(seen)


def test_statement_count_does_not_grow_with_the_batch(
    db_session: Session, source: DataSource
) -> None:
    small, large = _new_batch(db_session, source), _new_batch(db_session, source)
    _import(db_session, small, [_rec(i, _id(i)) for i in range(5)])
    _import(db_session, large, [_rec(i, _id(100 + i), user=DROP) for i in range(50)])
    assert _statements(db_session, small.id) == _statements(db_session, large.id) == 1


# --- existing_record_indexes --------------------------------------------------------------------


def test_existing_indexes_of_an_empty_batch(db_session: Session, batch: ImportBatch) -> None:
    assert existing_record_indexes(db_session, batch.id) == set()


def test_existing_indexes_include_every_outcome_of_this_batch_only(
    db_session: Session, source: DataSource
) -> None:
    first, other = _new_batch(db_session, source), _new_batch(db_session, source)
    _import(db_session, first, [_rec(0, _id(1)), _rec(2, _id(1)), _parser_rejected(5)])
    _import(db_session, other, [_rec(1, _id(2)), _rec(7, _id(3))])
    assert existing_record_indexes(db_session, first.id) == {0, 2, 5}
    assert existing_record_indexes(db_session, other.id) == {1, 7}
