"""Database constraints for data sources, import batches and raw records (M2 plan step 2).

Synthetic data only. Negative cases assert the SQLSTATE and the constraint name, so a test can't
pass on the wrong error.
"""

import hashlib
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from psycopg import errors as pg_errors
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    DataSource,
    DuplicatePolicy,
    ImportBatch,
    ImportFormat,
    Project,
    RawRecord,
    RecordOutcome,
)

UNIQUE = "23505"
CHECK = "23514"
FOREIGN_KEY = "23503"
RESTRICT = "23001"
APPEND_ONLY = "55000"  # raised by the raw_records_append_only trigger

# Bangla with combining marks, ZWJ/ZWNJ, emoji and Latin — synthetic text.
MIXED_TEXT = "ক্ষিপ্র‍তা ‌পরীক্ষা 🇧🇩👩🏽‍💻 test কাল্পনিক পোস্ট"
assert "‍" in MIXED_TEXT and "‌" in MIXED_TEXT  # guard against editors stripping them

SHA_A = hashlib.sha256(b"a").hexdigest()
SHA_B = hashlib.sha256(b"b").hexdigest()


def _hex32() -> str:
    return uuid.uuid4().hex


def _expect_violation(
    session: Session, sqlstate: str, constraint: str | None, action: Callable[[], object]
) -> None:
    with pytest.raises(IntegrityError) as excinfo:
        with session.begin_nested():
            action()
            session.flush()
    orig = excinfo.value.orig
    assert isinstance(orig, pg_errors.Error)
    assert orig.sqlstate == sqlstate
    if constraint is not None:
        assert orig.diag.constraint_name == constraint


def _expect_db_error(
    session: Session, sqlstate: str, action: Callable[[], object]
) -> pg_errors.Error:
    with pytest.raises(DBAPIError) as excinfo:
        with session.begin_nested():
            action()
            session.flush()
    orig = excinfo.value.orig
    assert isinstance(orig, pg_errors.Error)
    assert orig.sqlstate == sqlstate
    return orig


def _add(session: Session, obj: object) -> Callable[[], object]:
    return lambda: session.add(obj)


@pytest.fixture
def project(db_session: Session) -> Project:
    p = Project(slug=f"proj-{_hex32()[:8]}", name="Synthetic Project", default_language="bn")
    db_session.add(p)
    db_session.flush()
    return p


@pytest.fixture
def source(db_session: Session, project: Project) -> DataSource:
    s = _source(project)
    db_session.add(s)
    db_session.flush()
    return s


@pytest.fixture
def batch(db_session: Session, source: DataSource) -> ImportBatch:
    b = _batch(source)
    db_session.add(b)
    db_session.flush()
    return b


def _source(project: Project, **overrides: Any) -> DataSource:
    fields: dict[str, Any] = {
        "project_id": project.id,
        "name": f"Synthetic source {_hex32()[:6]}",
        "source_platform": "facebook",
        "adapter": "apify.facebook_posts",
    }
    return DataSource(**(fields | overrides))


def _batch(source: DataSource, **overrides: Any) -> ImportBatch:
    fields: dict[str, Any] = {
        "project_id": source.project_id,
        "data_source_id": source.id,
        "format": ImportFormat.JSONL,
        "adapter": source.adapter,
        "adapter_version": 1,
        "app_version": "0.1.0",
        "language_tag": "bn",
        "file_storage_key": f"imports/{_hex32()}",
        "file_sha256": SHA_A,
        "file_byte_size": 123,
    }
    return ImportBatch(**(fields | overrides))


def _record(batch: ImportBatch, **overrides: Any) -> RawRecord:
    fields: dict[str, Any] = {
        "project_id": batch.project_id,
        "import_batch_id": batch.id,
        "record_index": 0,
        "line_number": 1,
        "payload": {"postId": "9000000000000001"},
        "payload_sha256": SHA_A,
        "content_sha256": SHA_B,
        "source_record_id": "9000000000000001",
        "outcome": RecordOutcome.ACCEPTED,
    }
    return RawRecord(**(fields | overrides))


# --- defaults and enum guards -------------------------------------------------------------


def test_defaults(db_session: Session, batch: ImportBatch, source: DataSource) -> None:
    record = _record(batch)
    db_session.add(record)
    db_session.flush()
    for obj in (source, batch, record):
        db_session.refresh(obj)
    assert source.description == ""
    assert batch.duplicate_policy == DuplicatePolicy.SKIP_EXISTING
    assert batch.original_filename == ""
    assert batch.uploaded_by_user_id is None
    assert batch.completed_at is None and batch.records_total is None
    assert record.issues == []
    assert record.content_changed is None
    assert record.id.version == 7 and batch.id.version == 7 and source.id.version == 7


@pytest.mark.parametrize("fmt", list(ImportFormat))
def test_every_import_format_is_allowed(
    db_session: Session, source: DataSource, fmt: ImportFormat
) -> None:
    db_session.add(_batch(source, format=fmt))
    db_session.flush()


@pytest.mark.parametrize("policy", list(DuplicatePolicy))
def test_every_duplicate_policy_is_allowed(
    db_session: Session, source: DataSource, policy: DuplicatePolicy
) -> None:
    db_session.add(_batch(source, duplicate_policy=policy))
    db_session.flush()


@pytest.mark.parametrize("outcome", list(RecordOutcome))
def test_every_record_outcome_is_allowed(
    db_session: Session, batch: ImportBatch, outcome: RecordOutcome
) -> None:
    extra: dict[str, Any] = {}
    if outcome is RecordOutcome.DUPLICATE:
        extra["content_changed"] = False
    if outcome is RecordOutcome.REJECTED:
        extra["issues"] = [{"code": "missing_field", "field": "postId", "severity": "error"}]
        extra["content_sha256"] = None
    db_session.add(_record(batch, outcome=outcome, **extra))
    db_session.flush()


# --- data_sources ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"name": " \t\n"}, "ck_data_sources_name_not_blank"),
        ({"source_platform": "Facebook"}, "ck_data_sources_platform_format"),
        ({"source_platform": "face-book"}, "ck_data_sources_platform_format"),
        ({"source_platform": ""}, "ck_data_sources_platform_format"),
        ({"adapter": "Apify.facebook_posts"}, "ck_data_sources_adapter_format"),
        ({"adapter": "apify..facebook_posts"}, "ck_data_sources_adapter_format"),
        ({"adapter": ".apify"}, "ck_data_sources_adapter_format"),
        ({"adapter": "apify/facebook"}, "ck_data_sources_adapter_format"),
    ],
)
def test_data_source_checks(
    db_session: Session, project: Project, overrides: dict[str, Any], constraint: str
) -> None:
    _expect_violation(
        db_session, CHECK, constraint, _add(db_session, _source(project, **overrides))
    )


def test_data_source_name_unique_per_project(db_session: Session, project: Project) -> None:
    db_session.add(_source(project, name="Pages A"))
    db_session.flush()
    _expect_violation(
        db_session,
        UNIQUE,
        "uq_data_sources_project_name",
        _add(db_session, _source(project, name="Pages A")),
    )
    other = Project(slug=f"other-{_hex32()[:8]}", name="Other", default_language="bn")
    db_session.add(other)
    db_session.flush()
    db_session.add(_source(other, name="Pages A"))  # same name, other project: fine
    db_session.flush()


def test_project_with_data_source_cannot_be_deleted(
    db_session: Session, project: Project, source: DataSource
) -> None:
    _expect_violation(
        db_session,
        RESTRICT,
        "fk_data_sources_project_id_projects",
        lambda: db_session.execute(delete(Project).where(Project.id == project.id)),
    )


# --- import_batches -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"format": "csv"}, "ck_import_batches_format"),
        ({"duplicate_policy": "overwrite"}, "ck_import_batches_duplicate_policy"),
        ({"adapter_version": 0}, "ck_import_batches_adapter_version_positive"),
        ({"app_version": " "}, "ck_import_batches_app_version_not_blank"),
        ({"language_tag": ""}, "ck_import_batches_language_tag_not_blank"),
        ({"file_storage_key": "imports/../../etc/passwd"}, "ck_import_batches_file_storage_key"),
        ({"file_storage_key": "media/" + "a" * 32}, "ck_import_batches_file_storage_key"),
        ({"file_storage_key": "imports/" + "A" * 32}, "ck_import_batches_file_storage_key"),
        ({"file_sha256": SHA_A.upper()}, "ck_import_batches_file_sha256"),
        ({"file_sha256": "0" * 63 + "g"}, "ck_import_batches_file_sha256"),
        ({"file_byte_size": -1}, "ck_import_batches_file_byte_size"),
    ],
)
def test_import_batch_checks(
    db_session: Session, source: DataSource, overrides: dict[str, Any], constraint: str
) -> None:
    _expect_violation(db_session, CHECK, constraint, _add(db_session, _batch(source, **overrides)))


def test_storage_key_is_unique(db_session: Session, source: DataSource) -> None:
    key = f"imports/{_hex32()}"
    db_session.add(_batch(source, file_storage_key=key))
    db_session.flush()
    _expect_violation(
        db_session,
        UNIQUE,
        "uq_import_batches_file_storage_key",
        _add(db_session, _batch(source, file_storage_key=key)),
    )


def test_same_file_may_be_imported_twice(db_session: Session, source: DataSource) -> None:
    db_session.add_all([_batch(source, file_sha256=SHA_A), _batch(source, file_sha256=SHA_A)])
    db_session.flush()


def test_data_source_must_belong_to_batch_project(db_session: Session, source: DataSource) -> None:
    other = Project(slug=f"other-{_hex32()[:8]}", name="Other", default_language="bn")
    db_session.add(other)
    db_session.flush()
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_import_batches_data_source_project",
        _add(db_session, _batch(source, project_id=other.id)),
    )


def test_uploader_must_exist(db_session: Session, source: DataSource) -> None:
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_import_batches_uploaded_by_user_id_users",
        _add(db_session, _batch(source, uploaded_by_user_id=uuid.uuid4())),
    )


def test_data_source_with_batches_cannot_be_deleted(
    db_session: Session, source: DataSource, batch: ImportBatch
) -> None:
    _expect_violation(
        db_session,
        RESTRICT,
        "fk_import_batches_data_source_project",
        lambda: db_session.execute(delete(DataSource).where(DataSource.id == source.id)),
    )


RESULTS: dict[str, Any] = {
    "records_total": 3,
    "records_accepted": 1,
    "records_duplicate": 1,
    "records_rejected": 1,
    "issue_counts": {"missing_field": 1},
    "completed_at": datetime(2026, 1, 1, tzinfo=UTC),
}


@pytest.mark.parametrize("missing", list(RESULTS))
def test_results_are_written_all_together(
    db_session: Session, source: DataSource, missing: str
) -> None:
    partial = RESULTS | {missing: None}
    _expect_violation(
        db_session,
        CHECK,
        "ck_import_batches_results_all_or_none",
        _add(db_session, _batch(source, **partial)),
    )


def test_completed_batch_with_all_results(db_session: Session, source: DataSource) -> None:
    db_session.add(_batch(source, **RESULTS))
    db_session.flush()


def test_issue_counts_must_be_an_object(db_session: Session, source: DataSource) -> None:
    _expect_violation(
        db_session,
        CHECK,
        "ck_import_batches_issue_counts_object",
        _add(db_session, _batch(source, **(RESULTS | {"issue_counts": ["missing_field"]}))),
    )


@pytest.mark.parametrize(
    "bad", [{"records_total": 4}, {"records_accepted": -1, "records_total": 1}]
)
def test_result_counts_must_add_up(
    db_session: Session, source: DataSource, bad: dict[str, Any]
) -> None:
    _expect_violation(
        db_session,
        CHECK,
        "ck_import_batches_record_counts",
        _add(db_session, _batch(source, **(RESULTS | bad))),
    )


# --- raw_records ----------------------------------------------------------------------------

REJECT_ISSUE = [{"code": "missing_field", "field": "postId", "severity": "error"}]


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"outcome": "skipped"}, "ck_raw_records_outcome"),
        ({"record_index": -1}, "ck_raw_records_record_index"),
        ({"line_number": 0}, "ck_raw_records_line_number"),
        ({"payload_sha256": "x" * 64}, "ck_raw_records_payload_sha256"),
        ({"content_sha256": SHA_A.upper()}, "ck_raw_records_content_sha256"),
        ({"payload_sha256": None}, "ck_raw_records_payload_hash"),
        ({"payload": ["not", "an", "object"]}, "ck_raw_records_payload"),
        ({"issues": {"code": "x"}}, "ck_raw_records_issues_array"),
        (
            {"outcome": "rejected", "issues": [], "content_sha256": None},
            "ck_raw_records_rejected_has_issues",
        ),
        (
            {"outcome": "rejected", "issues": {"code": "x"}, "content_sha256": None},
            "ck_raw_records_issues_array",
        ),
        ({"source_record_id": None}, "ck_raw_records_kept_has_identity"),
        ({"content_sha256": None}, "ck_raw_records_kept_has_identity"),
        (
            {"outcome": "duplicate", "content_changed": False, "content_sha256": None},
            "ck_raw_records_kept_has_identity",
        ),
        (
            {"outcome": "rejected", "issues": REJECT_ISSUE},
            "ck_raw_records_rejected_has_no_content",
        ),
        ({"payload": None, "payload_sha256": None}, "ck_raw_records_kept_has_payload"),
        ({"outcome": "duplicate"}, "ck_raw_records_content_changed"),
        ({"content_changed": True}, "ck_raw_records_content_changed"),
    ],
)
def test_raw_record_checks(
    db_session: Session, batch: ImportBatch, overrides: dict[str, Any], constraint: str
) -> None:
    _expect_violation(db_session, CHECK, constraint, _add(db_session, _record(batch, **overrides)))


def test_rejected_record_may_have_no_payload(db_session: Session, batch: ImportBatch) -> None:
    db_session.add(
        _record(
            batch,
            outcome=RecordOutcome.REJECTED,
            payload=None,
            payload_sha256=None,
            content_sha256=None,
            source_record_id=None,
            issues=REJECT_ISSUE,
        )
    )
    db_session.flush()


def test_raw_record_batch_must_exist(db_session: Session, batch: ImportBatch) -> None:
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_raw_records_import_batch_project",
        _add(db_session, _record(batch, import_batch_id=uuid.uuid4())),
    )


def test_raw_record_must_be_in_its_batch_project(db_session: Session, batch: ImportBatch) -> None:
    other = Project(slug=f"other-{_hex32()[:8]}", name="Other", default_language="bn")
    db_session.add(other)
    db_session.flush()
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_raw_records_import_batch_project",
        _add(db_session, _record(batch, project_id=other.id)),
    )


def test_record_index_unique_per_batch(
    db_session: Session, batch: ImportBatch, source: DataSource
) -> None:
    db_session.add(_record(batch, record_index=5))
    db_session.flush()
    _expect_violation(
        db_session,
        UNIQUE,
        "uq_raw_records_batch_index",
        _add(db_session, _record(batch, record_index=5)),
    )
    other_batch = _batch(source)
    db_session.add(other_batch)
    db_session.flush()
    db_session.add(_record(other_batch, record_index=5))  # same index, other batch: fine
    db_session.flush()


def test_raw_records_are_append_only(db_session: Session, batch: ImportBatch) -> None:
    record = _record(batch)
    db_session.add(record)
    db_session.flush()
    # line_number=2 is valid in itself: only the trigger can reject it.
    err = _expect_db_error(
        db_session,
        APPEND_ONLY,
        lambda: db_session.execute(
            update(RawRecord).where(RawRecord.id == record.id).values(line_number=2)
        ),
    )
    assert err.diag.message_primary == "UPDATE on append-only table raw_records"
    err = _expect_db_error(
        db_session,
        APPEND_ONLY,
        lambda: db_session.execute(delete(RawRecord).where(RawRecord.id == record.id)),
    )
    assert err.diag.message_primary == "DELETE on append-only table raw_records"
    # Statement-level TRUNCATE is not blocked (test teardown relies on it).
    with db_session.begin_nested():
        db_session.execute(text("TRUNCATE raw_records CASCADE"))
        assert db_session.scalar(select(RawRecord.id)) is None


def test_batch_with_records_cannot_be_deleted(db_session: Session, batch: ImportBatch) -> None:
    db_session.add(_record(batch))
    db_session.flush()
    _expect_violation(
        db_session,
        RESTRICT,
        "fk_raw_records_import_batch_project",
        lambda: db_session.execute(delete(ImportBatch).where(ImportBatch.id == batch.id)),
    )


def test_payload_unicode_round_trip(db_session: Session, batch: ImportBatch) -> None:
    payload = {
        "text": MIXED_TEXT,
        "user": {"name": MIXED_TEXT},
        MIXED_TEXT: "key with Bangla, ZWJ/ZWNJ and emoji",
        "n": 1.5,
        "big": 2**60,
    }
    record = _record(batch, payload=payload)
    db_session.add(record)
    db_session.flush()
    stored = db_session.scalar(
        select(RawRecord.payload)
        .where(RawRecord.id == record.id)
        .execution_options(populate_existing=True)
    )
    assert stored == payload
    assert stored is not None and stored["text"].encode() == MIXED_TEXT.encode()


@pytest.mark.parametrize(
    ("bad", "sqlstate"),
    [
        ("a\x00b", "22P05"),  # untranslatable_character: jsonb can't hold \u0000
        ("\ud800", "22P02"),  # invalid_text_representation: lone surrogate escape
    ],
)
def test_jsonb_rejects_unstorable_text(
    db_session: Session, batch: ImportBatch, bad: str, sqlstate: str
) -> None:
    """PostgreSQL itself refuses these: the parser must reject them first (M2 plan step 3)."""
    _expect_db_error(db_session, sqlstate, _add(db_session, _record(batch, payload={"text": bad})))


# --- collation ------------------------------------------------------------------------------

C_COLUMNS = {
    ("data_sources", "source_platform"),
    ("data_sources", "adapter"),
    ("import_batches", "adapter"),
    ("import_batches", "file_storage_key"),
    ("import_batches", "file_sha256"),
    ("raw_records", "payload_sha256"),
    ("raw_records", "content_sha256"),
    ("raw_records", "source_record_id"),
}


def test_identifier_columns_use_c_collation(db_session: Session) -> None:
    rows = db_session.execute(
        text(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND collation_name = 'C'"
        )
    ).all()
    found = {(t, c) for t, c in rows if t in {"data_sources", "import_batches", "raw_records"}}
    assert found == C_COLUMNS
