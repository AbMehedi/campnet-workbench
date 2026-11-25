"""The committed export files through the whole chain (M2-04d; docs/plans/M2-04d-fixtures.md).

parser -> adapter -> ``run_import`` -> batch results, with real commits. Expected values are
written out by hand from the plan's tables, not computed from the output.
"""

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from app.ingestion.parsers import iter_records
from app.models import ImportFormat, Post, RawRecord, RecordOutcome
from app.services.imports import run_import
from tests.integration.helpers import (
    Factory,
    Ids,
    _another_batch,
    _batch_row,
    _count,
    _outcomes,
    _project,
)
from tests.support.apify_records import MIXED_TEXT
from tests.support.fixtures import EDGE_CASES, SMALL_JSON, SMALL_JSONL, open_fixture

ACC, DUP, REJ = RecordOutcome.ACCEPTED, RecordOutcome.DUPLICATE, RecordOutcome.REJECTED
SMALL_ISSUES = {"unsupported_media_type": 1, "missing_author": 1}
EDGE_OUTCOMES = [
    (0, ACC, None),
    (1, REJ, None),  # no postId
    (2, REJ, None),  # numeric postId
    (3, ACC, None),  # naive time, valid timestamp
    (4, ACC, None),  # naive time only
    (5, ACC, None),  # time and timestamp disagree
    (6, REJ, None),  # \u0000
    (7, REJ, None),  # lone surrogate
    (8, REJ, None),  # not an object
    (9, REJ, None),  # malformed
    (10, DUP, True),  # same postId as 0, edited text
]
EDGE_ISSUES = {
    "missing_field": 1,
    "invalid_type": 1,
    "naive_timestamp": 2,
    "timestamp_mismatch": 1,
    "unsupported_null_character": 1,
    "invalid_unicode": 1,
    "not_an_object": 1,
    "invalid_json": 1,
}


def _import(sm: Factory, batch_id: Any, name: str, **options: Any) -> None:
    fmt = ImportFormat.JSON if name.endswith(".json") else ImportFormat.JSONL
    with open_fixture(name) as stream:  # the stream must stay open while records are read
        run_import(sm, batch_id, iter_records(stream, fmt), **options)


def _stored(sm: Factory, ids: Ids) -> list[RawRecord]:
    with sm() as session:
        stmt = select(RawRecord).where(RawRecord.import_batch_id == ids.batch_id)
        return list(session.scalars(stmt.order_by(RawRecord.record_index)))


def _post(sm: Factory, source_record_id: str) -> Post:
    with sm() as session:
        return session.scalars(select(Post).where(Post.source_record_id == source_record_id)).one()


def test_small_file_imports_the_same_from_json_and_jsonl(
    committed_sessionmaker: Factory,
) -> None:
    sm = committed_sessionmaker
    as_json, as_jsonl = _project(sm), _project(sm)
    _import(sm, as_json.batch_id, SMALL_JSON)
    _import(sm, as_jsonl.batch_id, SMALL_JSONL)

    expected = [(i, ACC, None) for i in range(6)]
    assert _outcomes(sm, as_json.batch_id) == expected == _outcomes(sm, as_jsonl.batch_id)
    for ids in (as_json, as_jsonl):
        batch = _batch_row(sm, ids.batch_id)
        assert (batch.records_total, batch.records_accepted) == (6, 6)
        assert (batch.records_duplicate, batch.records_rejected) == (0, 0)
        assert batch.issue_counts == SMALL_ISSUES and batch.completed_at is not None
    assert _count(sm, Post) == 12  # six per project

    with open_fixture(SMALL_JSONL) as stream:  # raw payloads equal the parsed input
        parsed = {r.index: r.payload for r in iter_records(stream, ImportFormat.JSONL)}
    assert {r.record_index: r.payload for r in _stored(sm, as_jsonl)} == parsed


def test_the_mixed_text_survives_into_the_post_byte_for_byte(
    committed_sessionmaker: Factory,
) -> None:
    sm = committed_sessionmaker
    ids = _project(sm)
    _import(sm, ids.batch_id, SMALL_JSONL)
    post = _post(sm, "9000000000000101")
    assert post.text_original is not None
    assert post.text_original.encode() == MIXED_TEXT.encode()
    assert _post(sm, "9000000000000103").text_original is None  # the record without text


def test_importing_the_small_file_again_gives_only_duplicates(
    committed_sessionmaker: Factory,
) -> None:
    sm = committed_sessionmaker
    first = _project(sm)
    again = _another_batch(sm, first)
    _import(sm, first.batch_id, SMALL_JSONL)
    _import(sm, again, SMALL_JSONL)

    assert _outcomes(sm, again) == [(i, DUP, False) for i in range(6)]
    assert _count(sm, Post) == 6
    batch = _batch_row(sm, again)
    assert (batch.records_accepted, batch.records_duplicate) == (0, 6)
    assert batch.issue_counts == SMALL_ISSUES  # the issues are stored again with each record


def test_edge_case_file(committed_sessionmaker: Factory) -> None:
    sm = committed_sessionmaker
    ids = _project(sm)
    _import(sm, ids.batch_id, EDGE_CASES)

    assert _outcomes(sm, ids.batch_id) == EDGE_OUTCOMES
    batch = _batch_row(sm, ids.batch_id)
    assert (batch.records_total, batch.records_accepted) == (11, 4)
    assert (batch.records_duplicate, batch.records_rejected) == (1, 6)
    assert batch.issue_counts == EDGE_ISSUES
    assert _count(sm, Post) == 4

    stored = _stored(sm, ids)
    assert stored[10].line_number == 12  # the blank line 11 is not a record
    # Rejected by the parser: nothing readable or storable was kept.
    assert [stored[i].payload for i in (6, 7, 8, 9)] == [None] * 4
    # Rejected by the adapter: the payload is kept.
    assert stored[1].payload is not None and stored[2].payload is not None
    assert stored[0].content_sha256 != stored[10].content_sha256  # the edit changed the content

    assert _post(sm, "9000000000000204").published_at == datetime(2024, 5, 5, 10, tzinfo=UTC)
    assert _post(sm, "9000000000000205").published_at is None
    assert _post(sm, "9000000000000206").published_at == datetime(2024, 5, 7, 10, tzinfo=UTC)


def test_a_resumed_import_of_the_file_matches_a_clean_run(
    committed_sessionmaker: Factory,
) -> None:
    sm = committed_sessionmaker
    ids, clean = _project(sm), _project(sm)
    calls: list[int] = []

    def fail_on_second_chunk(_session: object, stored: int) -> None:
        calls.append(stored)
        if len(calls) == 2:
            raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError, match="simulated crash"):
        _import(sm, ids.batch_id, EDGE_CASES, max_records=3, on_chunk=fail_on_second_chunk)
    assert [i for i, *_ in _outcomes(sm, ids.batch_id)] == [0, 1, 2]
    assert _batch_row(sm, ids.batch_id).completed_at is None

    _import(sm, ids.batch_id, EDGE_CASES, max_records=3)
    _import(sm, clean.batch_id, EDGE_CASES, max_records=3)
    assert _outcomes(sm, ids.batch_id) == EDGE_OUTCOMES == _outcomes(sm, clean.batch_id)
    assert _batch_row(sm, ids.batch_id).issue_counts == EDGE_ISSUES
