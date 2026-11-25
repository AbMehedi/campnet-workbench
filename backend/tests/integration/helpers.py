"""Shared helpers for integration tests that touch the ingestion tables.

Synthetic data only. Negative cases assert the SQLSTATE and the constraint name, so a test can't
pass on the wrong error.
"""

import hashlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from psycopg import errors as pg_errors
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    DataSource,
    ImportBatch,
    ImportFormat,
    Post,
    Project,
    RawRecord,
    RecordOutcome,
)
from tests.support.apify_records import MIXED_TEXT as MIXED_TEXT  # re-export: one definition

UNIQUE = "23505"
CHECK = "23514"
FOREIGN_KEY = "23503"
RESTRICT = "23001"
APPEND_ONLY = "55000"  # raised by the raw_records_append_only trigger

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


Factory = sessionmaker[Session]


@dataclass(frozen=True)
class Ids:
    project_id: uuid.UUID
    source_id: uuid.UUID
    batch_id: uuid.UUID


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
