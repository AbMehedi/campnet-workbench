"""Database constraints for posts (M2 plan step 4b, ADR 0006).

Synthetic data only. Every negative case asserts the SQLSTATE and the constraint name, and breaks
exactly one unique or foreign key at a time: PostgreSQL reports CHECKs first, then unique
indexes, then foreign keys, and two violations of the same kind report an unpredictable one.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.orm import Session

from app.models import DataSource, ImportBatch, Post, Project, RawRecord, RecordOutcome
from tests.integration.helpers import (
    APPEND_ONLY,
    CHECK,
    FOREIGN_KEY,
    MIXED_TEXT,
    RESTRICT,
    UNIQUE,
    _add,
    _batch,
    _expect_db_error,
    _expect_violation,
    _hex32,
    _record,
    _source,
)

OTHER_PLATFORM = "synthetic_other"
REJECT_ISSUE = [{"code": "missing_field", "field": "postId", "severity": "error"}]


def _raw(batch: ImportBatch, source_record_id: str | None, index: int = 0) -> RawRecord:
    return _record(
        batch, record_index=index, line_number=index + 1, source_record_id=source_record_id
    )


def _post(source: DataSource, raw: RawRecord, **overrides: Any) -> Post:
    fields: dict[str, Any] = {
        "project_id": source.project_id,
        "data_source_id": source.id,
        "raw_record_id": raw.id,
        "source_platform": source.source_platform,
        "source_record_id": raw.source_record_id,
        "language_tag": "bn",
        "text_original": MIXED_TEXT,
    }
    return Post(**(fields | overrides))


def _flush(session: Session, *objs: object) -> None:
    session.add_all(objs)
    session.flush()


@pytest.fixture
def raw(db_session: Session, batch: ImportBatch) -> RawRecord:
    r = _raw(batch, "9000000000000001")
    _flush(db_session, r)
    return r


@pytest.fixture
def post(db_session: Session, source: DataSource, raw: RawRecord) -> Post:
    p = _post(source, raw)
    _flush(db_session, p)
    return p


def _second_source(
    session: Session, project: Project, platform: str = OTHER_PLATFORM
) -> DataSource:
    s = _source(project, source_platform=platform)
    _flush(session, s)
    return s


def _other_project(session: Session) -> Project:
    p = Project(slug=f"proj-{_hex32()[:8]}", name="Other Synthetic Project", default_language="bn")
    _flush(session, p)
    return p


# --- defaults and round trip ----------------------------------------------------------------


def test_defaults(db_session: Session, source: DataSource, raw: RawRecord) -> None:
    p = _post(source, raw)
    _flush(db_session, p)
    db_session.refresh(p)
    assert p.source_metadata == {}
    assert p.source_url is None and p.published_at is None and p.author_ref is None
    assert p.id.version == 7
    columns = db_session.scalars(
        text("SELECT column_name FROM information_schema.columns WHERE table_name = 'posts'")
    ).all()
    assert "updated_at" not in columns and "created_at" in columns


def test_unicode_and_timestamp_round_trip(
    db_session: Session, source: DataSource, raw: RawRecord
) -> None:
    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    p = _post(
        source,
        raw,
        text_original=MIXED_TEXT,
        published_at=when,
        author_ref=MIXED_TEXT,
        source_metadata={"author_name": MIXED_TEXT, MIXED_TEXT: [1, 2.5, None]},
    )
    _flush(db_session, p)
    stored = db_session.scalars(
        select(Post).where(Post.id == p.id).execution_options(populate_existing=True)
    ).one()
    assert stored.text_original is not None
    assert stored.text_original.encode() == MIXED_TEXT.encode()
    assert stored.author_ref == MIXED_TEXT
    assert stored.source_metadata == {"author_name": MIXED_TEXT, MIXED_TEXT: [1, 2.5, None]}
    assert stored.published_at == when and stored.published_at.utcoffset() is not None


def test_empty_text_and_missing_text_stay_distinct(
    db_session: Session, source: DataSource, batch: ImportBatch
) -> None:
    empty, missing = _raw(batch, "A", 0), _raw(batch, "B", 1)
    _flush(db_session, empty, missing)
    _flush(db_session, _post(source, empty, text_original=""))
    _flush(db_session, _post(source, missing, text_original=None))
    stored = dict(db_session.execute(select(Post.source_record_id, Post.text_original)).all())
    assert stored == {"A": "", "B": None}


# --- CHECK constraints ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"language_tag": " \t"}, "ck_posts_language_tag_not_blank"),
        ({"author_ref": "  "}, "ck_posts_author_ref_not_blank"),
        ({"source_platform": "Facebook"}, "ck_posts_platform_format"),
        ({"source_metadata": []}, "ck_posts_source_metadata_object"),
        ({"source_metadata": None}, "ck_posts_source_metadata_object"),  # stored as JSON null
    ],
)
def test_post_checks(
    db_session: Session,
    source: DataSource,
    raw: RawRecord,
    overrides: dict[str, Any],
    constraint: str,
) -> None:
    _expect_violation(
        db_session, CHECK, constraint, _add(db_session, _post(source, raw, **overrides))
    )


def test_blank_source_record_id_is_rejected(
    db_session: Session, source: DataSource, batch: ImportBatch
) -> None:
    blank = _raw(batch, "  ")  # raw_records has no not-blank CHECK, so the identity FK holds
    _flush(db_session, blank)
    _expect_violation(
        db_session,
        CHECK,
        "ck_posts_source_record_id_not_blank",
        _add(db_session, _post(source, blank)),
    )


# --- unique constraints ---------------------------------------------------------------------


def test_same_source_identity_twice(
    db_session: Session, source: DataSource, batch: ImportBatch, post: Post
) -> None:
    again = _raw(batch, post.source_record_id, index=1)  # a different raw record, same key
    _flush(db_session, again)
    _expect_violation(
        db_session, UNIQUE, "uq_posts_source_identity", _add(db_session, _post(source, again))
    )


def test_two_posts_cannot_share_a_raw_record(
    db_session: Session, project: Project, raw: RawRecord, post: Post
) -> None:
    other = _second_source(db_session, project)
    _expect_violation(
        db_session,
        UNIQUE,
        "uq_posts_raw_record_id",
        _add(db_session, _post(other, raw)),  # platform differs, so the D4 key does not clash
    )


def test_same_source_record_id_on_another_platform_is_allowed(
    db_session: Session, project: Project, batch: ImportBatch, post: Post
) -> None:
    other = _second_source(db_session, project)
    r = _raw(batch, post.source_record_id, index=1)
    _flush(db_session, r)
    _flush(db_session, _post(other, r))


def test_same_source_record_id_in_another_project_is_allowed(
    db_session: Session, post: Post
) -> None:
    project2 = _other_project(db_session)
    source2 = _source(project2)
    _flush(db_session, source2)
    batch2 = _batch(source2)
    _flush(db_session, batch2)
    r = _raw(batch2, post.source_record_id)
    _flush(db_session, r)
    _flush(db_session, _post(source2, r))


# --- foreign keys ---------------------------------------------------------------------------


def test_raw_record_from_another_project_is_rejected(
    db_session: Session, source: DataSource
) -> None:
    project2 = _other_project(db_session)
    source2 = _source(project2)
    _flush(db_session, source2)
    batch2 = _batch(source2)
    _flush(db_session, batch2)
    foreign = _raw(batch2, "9000000000000001")
    _flush(db_session, foreign)
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_posts_raw_record_identity",
        _add(db_session, _post(source, foreign)),  # post in project 1, raw record in project 2
    )


def test_missing_raw_record_is_rejected(db_session: Session, source: DataSource) -> None:
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_posts_raw_record_identity",
        _add(
            db_session,
            Post(
                project_id=source.project_id,
                data_source_id=source.id,
                raw_record_id=uuid.uuid4(),
                source_platform=source.source_platform,
                source_record_id="9000000000000001",
                language_tag="bn",
            ),
        ),
    )


def test_raw_record_with_another_source_record_id_is_rejected(
    db_session: Session, source: DataSource, raw: RawRecord
) -> None:
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_posts_raw_record_identity",
        _add(db_session, _post(source, raw, source_record_id="9000000000000002")),
    )


def test_rejected_raw_record_cannot_be_referenced(
    db_session: Session, source: DataSource, batch: ImportBatch
) -> None:
    rejected = _record(
        batch,
        outcome=RecordOutcome.REJECTED,
        payload=None,
        payload_sha256=None,
        content_sha256=None,
        source_record_id=None,
        issues=REJECT_ISSUE,
    )
    _flush(db_session, rejected)
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_posts_raw_record_identity",
        _add(db_session, _post(source, rejected, source_record_id="9000000000000001")),
    )


def test_data_source_from_another_project_is_rejected(
    db_session: Session, raw: RawRecord, source: DataSource
) -> None:
    source2 = _source(_other_project(db_session))
    _flush(db_session, source2)
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_posts_data_source_project_platform",
        _add(db_session, _post(source, raw, data_source_id=source2.id)),
    )


def test_platform_must_match_the_data_sources(
    db_session: Session, source: DataSource, raw: RawRecord
) -> None:
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_posts_data_source_project_platform",
        _add(db_session, _post(source, raw, source_platform=OTHER_PLATFORM)),
    )


def test_platform_of_a_source_with_posts_cannot_change(
    db_session: Session, source: DataSource, post: Post
) -> None:
    _expect_violation(
        db_session,
        FOREIGN_KEY,
        "fk_posts_data_source_project_platform",
        lambda: db_session.execute(
            update(DataSource)
            .where(DataSource.id == source.id)
            .values(source_platform=OTHER_PLATFORM)
        ),
    )


def test_name_and_description_of_a_source_with_posts_can_change(
    db_session: Session, source: DataSource, post: Post
) -> None:
    db_session.execute(
        update(DataSource)
        .where(DataSource.id == source.id)
        .values(name="Renamed synthetic source", description="now described")
    )
    db_session.flush()


def test_data_source_with_posts_cannot_be_deleted(
    db_session: Session, project: Project, source: DataSource
) -> None:
    # The post's raw record sits in a batch of another source on the same platform, which the
    # database allows, so the only thing blocking the delete is the posts foreign key.
    holder = _second_source(db_session, project, platform=source.source_platform)
    holder_batch = _batch(holder)
    _flush(db_session, holder_batch)
    r = _raw(holder_batch, "9000000000000001")
    _flush(db_session, r)
    _flush(db_session, _post(source, r))
    _expect_violation(
        db_session,
        RESTRICT,
        "fk_posts_data_source_project_platform",
        lambda: db_session.execute(delete(DataSource).where(DataSource.id == source.id)),
    )


# --- append-only ----------------------------------------------------------------------------


def test_posts_cannot_be_updated(db_session: Session, post: Post) -> None:
    err = _expect_db_error(
        db_session,
        APPEND_ONLY,
        lambda: db_session.execute(
            update(Post).where(Post.id == post.id).values(text_original="x")
        ),
    )
    assert err.diag.message_primary == "UPDATE on append-only table posts"


def test_posts_cannot_be_deleted(db_session: Session, post: Post) -> None:
    err = _expect_db_error(
        db_session,
        APPEND_ONLY,
        lambda: db_session.execute(delete(Post).where(Post.id == post.id)),
    )
    assert err.diag.message_primary == "DELETE on append-only table posts"


def test_truncate_still_works_for_test_teardown(db_session: Session, post: Post) -> None:
    db_session.execute(text("TRUNCATE posts"))
    assert db_session.scalar(text("SELECT count(*) FROM posts")) == 0


# --- collation ------------------------------------------------------------------------------


def test_identifier_columns_use_c_collation(db_session: Session) -> None:
    rows = db_session.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'posts' AND collation_name = 'C'"
        )
    ).all()
    assert {name for (name,) in rows} == {"source_platform", "source_record_id", "author_ref"}
