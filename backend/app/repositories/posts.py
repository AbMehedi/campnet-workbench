"""Queries and inserts for ``posts``. Posts are append-only: there is no update or delete."""

import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from app.models import Post, RawRecord


def find_by_source_ids(
    session: Session, project_id: uuid.UUID, platform: str, source_ids: Collection[str]
) -> dict[str, str]:
    """Existing posts among ``source_ids``: source ID -> content hash of the post's raw record.

    One query for the whole chunk (no N+1). The hash is the original raw record's, because posts
    never change, so it is the baseline ``content_changed`` compares with (ADR 0006 §3).
    """
    ids = sorted(set(source_ids))
    if not ids:
        return {}
    rows = session.execute(
        select(Post.source_record_id, RawRecord.content_sha256)
        .join(RawRecord, RawRecord.id == Post.raw_record_id)
        .where(
            Post.project_id == project_id,
            Post.source_platform == platform,
            Post.source_record_id.in_(ids),
        )
    ).all()
    # An accepted raw record always has a hash (ck_raw_records_kept_has_identity).
    return {source_id: sha for source_id, sha in rows if sha is not None}


def insert_many(session: Session, rows: Sequence[Mapping[str, Any]]) -> None:
    if rows:  # an empty executemany would run an INSERT with no values
        session.execute(insert(Post), list(rows))
