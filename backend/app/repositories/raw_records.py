"""Inserts for ``raw_records``. Raw records are append-only: there is no update or delete."""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import insert
from sqlalchemy.orm import Session

from app.models import RawRecord


def insert_many(session: Session, rows: Sequence[Mapping[str, Any]]) -> None:
    if rows:  # an empty executemany would run an INSERT with no values
        session.execute(insert(RawRecord), list(rows))
