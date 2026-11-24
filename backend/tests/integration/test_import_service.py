"""``import_chunk`` and ``verify_batch_adapter`` (M2-04a; plan docs/plans/M2-04a-import-chunk.md).

Synthetic data only. The functions never commit, so these run on the rolled-back ``db_session``.
Behavior under real commits (retry, concurrent imports) is M2-04b.
"""

from collections.abc import Sequence
from typing import Any

import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ingestion.adapters import get_adapter
from app.ingestion.issues import FileErrorCode, ImportFileError, Issue, IssueCode, Severity
from app.ingestion.parsers import ParsedRecord, canonical_json_sha256
from app.models import DataSource, ImportBatch, Post, Project, RawRecord, RecordOutcome
from app.services.imports import (
    ChunkResult,
    ImportInvariantError,
    import_chunk,
    verify_batch_adapter,
)
from tests.integration.helpers import (
    APPEND_ONLY,
    MIXED_TEXT,
    _batch,
    _expect_db_error,
    _source,
)
from tests.support.apify_records import DROP, POST_ID, PUBLISHED, _record

ADAPTER = get_adapter("apify.facebook_posts", 1)
BAD_TEXT = ["not a string"]  # makes the adapter reject the record but keep its source ID


def _id(n: int) -> str:
    return f"90000000001{n:05d}"


def _rec(index: int, post_id: str = POST_ID, **overrides: Any) -> ParsedRecord:
    payload = _record(postId=post_id, **overrides)
    return ParsedRecord(index=index, line_number=index + 1, payload=payload, issue=None)


def _parser_rejected(index: int) -> ParsedRecord:
    issue = Issue(IssueCode.INVALID_JSON, Severity.ERROR)
    return ParsedRecord(index=index, line_number=index + 1, payload=None, issue=issue)


def _import(session: Session, batch: ImportBatch, records: Sequence[ParsedRecord]) -> ChunkResult:
    return import_chunk(session, batch=batch, adapter=ADAPTER, records=records)


def _raw(session: Session, batch: ImportBatch) -> list[RawRecord]:
    stmt = select(RawRecord).where(RawRecord.import_batch_id == batch.id)
    return list(session.scalars(stmt.order_by(RawRecord.record_index)))


def _posts(session: Session) -> list[Post]:
    return list(session.scalars(select(Post).order_by(Post.source_record_id)))


def _count(session: Session, model: type[Post] | type[RawRecord]) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def _new_batch(session: Session, source: DataSource) -> ImportBatch:
    b = _batch(source)
    session.add(b)
    session.flush()
    return b


def _outcomes(session: Session, batch: ImportBatch) -> list[tuple[str, bool | None]]:
    return [(r.outcome, r.content_changed) for r in _raw(session, batch)]


ACCEPTED = (RecordOutcome.ACCEPTED, None)
REJECTED = (RecordOutcome.REJECTED, None)
SAME = (RecordOutcome.DUPLICATE, False)
CHANGED = (RecordOutcome.DUPLICATE, True)


# --- one chunk ------------------------------------------------------------------------------


def test_mixed_chunk(db_session: Session, source: DataSource, batch: ImportBatch) -> None:
    result = _import(
        db_session,
        batch,
        [
            _rec(0, _id(1)),
            _rec(1, _id(2), text="second"),
            _rec(2, _id(3), text=BAD_TEXT),
            _parser_rejected(3),
            _rec(4, _id(1)),
        ],
    )
    assert result == ChunkResult(accepted=2, duplicate=1, rejected=2)
    assert _outcomes(db_session, batch) == [ACCEPTED, ACCEPTED, REJECTED, REJECTED, SAME]
    first, second = _posts(db_session)
    assert first.source_record_id == _id(1) and second.source_record_id == _id(2)
    assert first.text_original is not None
    assert first.text_original.encode() == MIXED_TEXT.encode()
    assert first.published_at == PUBLISHED
    assert first.project_id == source.project_id and first.data_source_id == source.id
    assert first.source_platform == "facebook" and first.language_tag == batch.language_tag
    assert first.author_ref is not None and first.source_metadata["author_name"]


def test_raw_records_are_stored_as_parsed(db_session: Session, batch: ImportBatch) -> None:
    records = [_rec(0, _id(1)), _rec(1, _id(2), text=BAD_TEXT), _parser_rejected(2)]
    _import(db_session, batch, records)
    ok, adapter_rejected, parser_rejected = _raw(db_session, batch)
    assert ok.payload == records[0].payload and ok.record_index == 0 and ok.line_number == 1
    assert ok.payload_sha256 == canonical_json_sha256(records[0].payload)
    assert ok.content_sha256 is not None and ok.source_record_id == _id(1)
    # Rejected by the adapter: the payload is kept, there is no fingerprint, the ID is as read.
    assert adapter_rejected.payload == records[1].payload
    assert adapter_rejected.content_sha256 is None and adapter_rejected.source_record_id == _id(2)
    assert adapter_rejected.issues == [
        {"code": "invalid_type", "field": "text", "severity": "error"}
    ]
    # Rejected by the parser: nothing was readable.
    assert parser_rejected.payload is None and parser_rejected.payload_sha256 is None
    assert parser_rejected.source_record_id is None and parser_rejected.line_number == 3
    assert parser_rejected.issues == [{"code": "invalid_json", "field": None, "severity": "error"}]
    assert _count(db_session, Post) == 1  # rejected records never get a post


def test_stored_raw_record_cannot_be_updated(db_session: Session, batch: ImportBatch) -> None:
    _import(db_session, batch, [_rec(0)])
    err = _expect_db_error(
        db_session,
        APPEND_ONLY,
        lambda: db_session.execute(update(RawRecord).values(outcome=RecordOutcome.REJECTED)),
    )
    assert err.diag.message_primary == "UPDATE on append-only table raw_records"


def test_warning_only_record_is_accepted(db_session: Session, batch: ImportBatch) -> None:
    result = _import(db_session, batch, [_rec(0, user=DROP)])
    assert result == ChunkResult(accepted=1, duplicate=0, rejected=0)
    (raw,) = _raw(db_session, batch)
    assert raw.issues == [{"code": "missing_author", "field": "user.id", "severity": "warning"}]
    assert _posts(db_session)[0].author_ref is None


def test_empty_chunk(db_session: Session, batch: ImportBatch) -> None:
    assert _import(db_session, batch, []) == ChunkResult(0, 0, 0)
    assert _count(db_session, RawRecord) == 0


def test_chunk_without_new_posts(db_session: Session, source: DataSource) -> None:
    _import(db_session, _new_batch(db_session, source), [_rec(0)])
    again = _new_batch(db_session, source)
    assert _import(db_session, again, [_rec(0), _parser_rejected(1)]) == ChunkResult(0, 1, 1)
    assert _count(db_session, Post) == 1 and _count(db_session, RawRecord) == 3


def test_record_with_neither_payload_nor_issue_is_refused(
    db_session: Session, batch: ImportBatch
) -> None:
    broken = ParsedRecord(index=0, line_number=1, payload=None, issue=None)
    with pytest.raises(ImportInvariantError) as excinfo:
        _import(db_session, batch, [broken])
    assert str(excinfo.value) == "a parsed record has neither a payload nor an issue"


# --- duplicates and content_changed ---------------------------------------------------------


def test_duplicates_across_batches(db_session: Session, source: DataSource) -> None:
    first = _new_batch(db_session, source)
    _import(db_session, first, [_rec(0, _id(1)), _rec(1, _id(2))])
    posts_before = [(p.id, p.text_original) for p in _posts(db_session)]

    second = _new_batch(db_session, source)
    assert _import(db_session, second, [_rec(0, _id(1)), _rec(1, _id(2))]).duplicate == 2
    assert _outcomes(db_session, second) == [SAME, SAME]

    third = _new_batch(db_session, source)
    _import(db_session, third, [_rec(0, _id(1), text="edited"), _rec(1, _id(2))])
    assert _outcomes(db_session, third) == [CHANGED, SAME]
    assert [(p.id, p.text_original) for p in _posts(db_session)] == posts_before  # posts unchanged


def test_baseline_is_the_original_post(db_session: Session, source: DataSource) -> None:
    """Scrapes 1, 2, 3 with 2 == 3 != 1: both later scrapes differ from the original post."""
    _import(db_session, _new_batch(db_session, source), [_rec(0)])
    for _ in range(2):
        later = _new_batch(db_session, source)
        _import(db_session, later, [_rec(0, text="a later scrape")])
        assert _outcomes(db_session, later) == [CHANGED]


def test_duplicate_inside_one_chunk_compares_with_the_first(
    db_session: Session, batch: ImportBatch
) -> None:
    _import(db_session, batch, [_rec(0), _rec(1), _rec(2, text="other")])
    assert _outcomes(db_session, batch) == [ACCEPTED, SAME, CHANGED]


@pytest.mark.parametrize(("third_text", "expected"), [(None, SAME), ("other", CHANGED)])
def test_rejected_record_is_not_an_occurrence_of_its_key(
    db_session: Session, batch: ImportBatch, third_text: str | None, expected: tuple[Any, Any]
) -> None:
    overrides = {} if third_text is None else {"text": third_text}
    _import(db_session, batch, [_rec(0, text=BAD_TEXT), _rec(1), _rec(2, **overrides)])
    assert _outcomes(db_session, batch) == [REJECTED, ACCEPTED, expected]
    assert [p.source_record_id for p in _posts(db_session)] == [POST_ID]


def test_rejected_record_with_an_existing_key_stays_rejected(
    db_session: Session, source: DataSource
) -> None:
    _import(db_session, _new_batch(db_session, source), [_rec(0)])
    later = _new_batch(db_session, source)
    _import(db_session, later, [_rec(0, text=BAD_TEXT)])
    assert _outcomes(db_session, later) == [REJECTED]
    assert _count(db_session, Post) == 1


def test_duplicate_across_chunks_of_one_batch(db_session: Session, batch: ImportBatch) -> None:
    _import(db_session, batch, [_rec(0, _id(1)), _rec(1, _id(2))])
    assert _import(db_session, batch, [_rec(2, _id(2)), _rec(3, _id(3))]) == ChunkResult(1, 1, 0)
    assert _outcomes(db_session, batch) == [ACCEPTED, ACCEPTED, SAME, ACCEPTED]


def test_the_key_is_scoped_to_the_project(
    db_session: Session, source: DataSource, project: Project, batch: ImportBatch
) -> None:
    _import(db_session, batch, [_rec(0)])
    # Same project, another data source of the same platform: still a duplicate.
    sibling = _source(project)
    db_session.add(sibling)
    db_session.flush()
    sibling_batch = _new_batch(db_session, sibling)
    _import(db_session, sibling_batch, [_rec(0)])
    assert _outcomes(db_session, sibling_batch) == [SAME]
    # Another project: the same source ID is a different post.
    other_project = Project(slug="other-synthetic", name="Other", default_language="bn")
    db_session.add(other_project)
    db_session.flush()
    other_source = _source(other_project)
    db_session.add(other_source)
    db_session.flush()
    other_batch = _new_batch(db_session, other_source)
    _import(db_session, other_batch, [_rec(0)])
    assert _outcomes(db_session, other_batch) == [ACCEPTED]
    assert _count(db_session, Post) == 2


def test_every_post_points_at_an_accepted_record_of_its_data_source(
    db_session: Session, source: DataSource
) -> None:
    for n in range(2):
        _import(db_session, _new_batch(db_session, source), [_rec(0, _id(n)), _rec(1, _id(9))])
    rows = db_session.execute(
        select(Post.data_source_id, RawRecord.outcome, ImportBatch.data_source_id)
        .join(RawRecord, RawRecord.id == Post.raw_record_id)
        .join(ImportBatch, ImportBatch.id == RawRecord.import_batch_id)
    ).all()
    assert len(rows) == 3
    assert all(
        outcome == RecordOutcome.ACCEPTED and post_source == batch_source
        for post_source, outcome, batch_source in rows
    )


# --- verify_batch_adapter -------------------------------------------------------------------


def _mismatched_batch(session: Session, project: Project, case: str) -> ImportBatch:
    source_fields: dict[str, Any] = {}
    batch_fields: dict[str, Any] = {}
    if case == "platform":
        source_fields = {"source_platform": "synthetic_other"}
    elif case == "source_adapter":
        source_fields = {"adapter": "apify.other"}
    elif case == "batch_adapter":
        batch_fields = {"adapter": "apify.other"}
    elif case == "batch_version":
        batch_fields = {"adapter_version": 2}
    source = _source(project, **source_fields)
    session.add(source)
    session.flush()
    batch = _batch(source, **batch_fields)
    session.add(batch)
    session.flush()
    return batch


@pytest.mark.parametrize("case", ["platform", "source_adapter", "batch_adapter", "batch_version"])
def test_adapter_mismatch_fails_before_anything_is_written(
    db_session: Session, project: Project, case: str
) -> None:
    batch = _mismatched_batch(db_session, project, case)
    with pytest.raises(ImportFileError) as excinfo:
        _import(db_session, batch, [_rec(0)])
    assert excinfo.value.code is FileErrorCode.ADAPTER_MISMATCH
    assert str(excinfo.value) == "ADAPTER_MISMATCH"
    assert _count(db_session, RawRecord) == 0 and _count(db_session, Post) == 0


def test_matching_adapter_passes(db_session: Session, batch: ImportBatch) -> None:
    verify_batch_adapter(db_session, batch, ADAPTER)


# --- cost, locking and error messages -------------------------------------------------------


def _statements(session: Session, batch: ImportBatch, records: Sequence[ParsedRecord]) -> int:
    seen: list[str] = []
    connection = session.connection()

    def count(*args: Any) -> None:
        seen.append(str(args[2]))

    event.listen(connection, "before_cursor_execute", count)
    try:
        _import(session, batch, records)
    finally:
        event.remove(connection, "before_cursor_execute", count)
    return len(seen)


def test_statement_count_does_not_grow_with_the_chunk(
    db_session: Session, source: DataSource
) -> None:
    small = _statements(
        db_session,
        _new_batch(db_session, source),
        [_rec(i, _id(i)) for i in range(5)],
    )
    large = _statements(
        db_session,
        _new_batch(db_session, source),
        [_rec(i, _id(100 + i)) for i in range(50)],
    )
    assert small == large


def test_the_project_lock_is_taken(db_session: Session, batch: ImportBatch) -> None:
    held = text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
    )
    assert db_session.scalar(held) == 0
    _import(db_session, batch, [_rec(0)])
    assert db_session.scalar(held) == 1  # taken, not shown to serialize: that is M2-04b's test


def test_database_errors_do_not_contain_record_values(
    db_session: Session, batch: ImportBatch
) -> None:
    records = [_rec(0)]
    _import(db_session, batch, records)
    with pytest.raises(IntegrityError) as excinfo:
        with db_session.begin_nested():
            _import(db_session, batch, records)  # replayed: same record_index
    message = str(excinfo.value)
    assert "uq_raw_records_batch_index" in message
    for value in (MIXED_TEXT, POST_ID, "Synthetic Page A", "9000000000000099"):
        assert value not in message
