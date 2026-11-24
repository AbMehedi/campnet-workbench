"""Inserts for ``raw_records``. Raw records are append-only: there is no update or delete."""

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from app.models import RawRecord


def insert_many(session: Session, rows: Sequence[Mapping[str, Any]]) -> None:
    if rows:  # an empty executemany would run an INSERT with no values
        session.execute(insert(RawRecord), list(rows))


def existing_record_indexes(session: Session, batch_id: uuid.UUID) -> set[int]:
    """The ``record_index`` of every stored record of the batch, rejected ones included."""
    stmt = select(RawRecord.record_index).where(RawRecord.import_batch_id == batch_id)
    return set(session.scalars(stmt))
