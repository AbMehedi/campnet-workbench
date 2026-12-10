"""``import_batches``: reads, and the results update (written only once)."""

import uuid

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import ImportBatch

# Both CTEs are one-row aggregates, so an empty batch gives zero counts and '{}', never NULL
# (ck_import_batches_results_all_or_none needs all result columns or none). The counts come
# from raw_records, so they stay right after a crash and a resumed run. An issue without a
# 'code' makes jsonb_object_agg fail on purpose: the app always writes one.
_FINALIZE_SQL = text(
    """
    WITH counts AS (
        SELECT count(*) AS total,
               count(*) FILTER (WHERE outcome = 'accepted') AS accepted,
               count(*) FILTER (WHERE outcome = 'duplicate') AS duplicate,
               count(*) FILTER (WHERE outcome = 'rejected') AS rejected
        FROM raw_records WHERE import_batch_id = :batch_id
    ), per_code AS (
        SELECT i ->> 'code' AS code, count(*) AS n
        FROM raw_records r CROSS JOIN LATERAL jsonb_array_elements(r.issues) AS i
        WHERE r.import_batch_id = :batch_id
        GROUP BY 1
    ), issues AS (
        SELECT coalesce(jsonb_object_agg(code, n), '{}'::jsonb) AS counts FROM per_code
    )
    UPDATE import_batches b
    SET records_total = counts.total,
        records_accepted = counts.accepted,
        records_duplicate = counts.duplicate,
        records_rejected = counts.rejected,
        issue_counts = issues.counts,
        completed_at = now()
    FROM counts, issues
    WHERE b.id = :batch_id AND b.completed_at IS NULL
    RETURNING b.id
    """
)


def finalize(session: Session, batch_id: uuid.UUID) -> bool:
    """Write the results once. False when the batch doesn't exist or is already finalized."""
    return session.execute(_FINALIZE_SQL, {"batch_id": batch_id}).first() is not None


def is_open(session: Session, batch_id: uuid.UUID) -> bool:
    """True while the batch exists and has not been finalized. Reads the database, not the ORM."""
    stmt = select(ImportBatch.id).where(
        ImportBatch.id == batch_id, ImportBatch.completed_at.is_(None)
    )
    return session.execute(stmt).first() is not None


def same_file_ids(
    session: Session, project_id: uuid.UUID, sha256: str, *, exclude: uuid.UUID, limit: int = 5
) -> list[uuid.UUID]:
    """Earlier batches of the project with the same file, newest first (UUIDv7 ids)."""
    stmt = (
        select(ImportBatch.id)
        .where(
            ImportBatch.project_id == project_id,
            ImportBatch.file_sha256 == sha256,
            ImportBatch.id != exclude,
        )
        .order_by(ImportBatch.id.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt))
