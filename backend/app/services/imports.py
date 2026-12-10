"""Import service: decide each record's outcome and store it (M2 plan step 5, M2-04a).

Every function takes the caller's ``Session`` and never commits. Raw payloads are inserted once
and never changed (AGENTS.md rule 4). Nothing here puts record values, post text or paths into a
result or an exception message (rule 6).
"""

import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.ingestion.adapters import NormalizedRecord, SourceAdapter, UnknownAdapterError, get_adapter
from app.ingestion.chunking import MAX_CHUNK_BYTES, MAX_CHUNK_RECORDS, chunk_records
from app.ingestion.issues import FileErrorCode, ImportFileError
from app.ingestion.parsers import ParsedRecord, canonical_json_sha256
from app.models import DataSource, ImportBatch, RecordOutcome
from app.repositories import import_batches, posts, raw_records

_LOCK_SQL = text(
    "SELECT pg_advisory_xact_lock("
    "hashtextextended('campnet.import:' || CAST(:project_id AS text), 0))"
)


class ImportInvariantError(Exception):
    """A parsed record broke the parser's contract. The message is fixed: it carries no data."""


_STATE_MESSAGE = "the import batch does not exist or is already finalized"


class ImportBatchStateError(Exception):
    """The batch is missing or already finalized. The message is fixed: no IDs, no data."""


@dataclass(frozen=True, slots=True)
class ChunkResult:
    accepted: int
    duplicate: int
    rejected: int


@dataclass(frozen=True, slots=True)
class _Prepared:
    record: ParsedRecord
    normalized: NormalizedRecord | None  # None: the parser already rejected the record
    payload_sha256: str | None
    issues: list[dict[str, str | None]]


def verify_batch_adapter(session: Session, batch: ImportBatch, adapter: SourceAdapter) -> None:
    """Raise ``ImportFileError(ADAPTER_MISMATCH)`` unless the adapter fits the batch.

    Without this, a wrong platform would surface as a chunk-level foreign-key violation.
    """
    data_source = session.get(DataSource, batch.data_source_id)
    if (
        data_source is None
        or batch.adapter != adapter.adapter_id
        or batch.adapter_version != adapter.version
        or data_source.adapter != adapter.adapter_id
        or data_source.source_platform != adapter.source_platform
    ):
        raise ImportFileError(FileErrorCode.ADAPTER_MISMATCH)


def _prepare(adapter: SourceAdapter, record: ParsedRecord) -> _Prepared:
    payload = record.payload
    payload_sha256 = canonical_json_sha256(payload) if payload is not None else None
    if record.issue is not None:  # the parser rejected it: the adapter never sees it
        return _Prepared(record, None, payload_sha256, [record.issue.to_json()])
    if payload is None:
        raise ImportInvariantError("a parsed record has neither a payload nor an issue")
    normalized = adapter.normalize(payload)
    return _Prepared(record, normalized, payload_sha256, [i.to_json() for i in normalized.issues])


def import_chunk(
    session: Session,
    *,
    batch: ImportBatch,
    adapter: SourceAdapter,
    records: Sequence[ParsedRecord],
) -> ChunkResult:
    """Decide the outcome of each record, then insert the raw records and the posts.

    Not idempotent: replaying a chunk violates ``uq_raw_records_batch_index``. Retry safety
    belongs to the caller that chunks the file (M2-04c). Raises ``ImportBatchStateError`` for a
    batch that is missing or already finalized, so stored counts can't drift from the records.
    """
    # Serialize imports per project until the transaction ends, so reading the existing posts
    # and inserting the new ones can't race. Relies on READ COMMITTED (the engine's default).
    session.execute(_LOCK_SQL, {"project_id": str(batch.project_id)})
    if not import_batches.is_open(session, batch.id):  # the database, not the possibly stale ORM
        raise ImportBatchStateError(_STATE_MESSAGE)
    verify_batch_adapter(session, batch, adapter)

    prepared = [_prepare(adapter, record) for record in records]
    candidates = {
        n.source_record_id
        for p in prepared
        if (n := p.normalized) is not None and n.post is not None and n.source_record_id
    }
    # Content hash of each existing post's raw record. Rejected records never read or write it:
    # they are not an occurrence of their key (ADR 0006 §3).
    baseline = posts.find_by_source_ids(
        session, batch.project_id, adapter.source_platform, candidates
    )

    raw_rows: list[dict[str, Any]] = []
    post_rows: list[dict[str, Any]] = []
    counts = {outcome: 0 for outcome in RecordOutcome}
    for p in prepared:
        record, normalized = p.record, p.normalized
        raw_id = uuid.uuid7()
        post = normalized.post if normalized else None
        key = normalized.source_record_id if normalized else None
        sha = normalized.content_sha256 if normalized else None
        content_changed: bool | None = None
        if normalized is None or post is None or key is None or sha is None:
            outcome = RecordOutcome.REJECTED
            sha = None
        elif key in baseline:
            outcome = RecordOutcome.DUPLICATE
            content_changed = sha != baseline[key]
        else:
            outcome = RecordOutcome.ACCEPTED
            baseline[key] = sha  # a later duplicate in this chunk compares with the first
            post_rows.append(
                {
                    "id": uuid.uuid7(),
                    "project_id": batch.project_id,
                    "data_source_id": batch.data_source_id,
                    "raw_record_id": raw_id,
                    "source_platform": adapter.source_platform,
                    "source_record_id": key,
                    "source_url": post.source_url,
                    "published_at": post.published_at,
                    "text_original": post.text_original,
                    "language_tag": batch.language_tag,
                    "author_ref": post.author_ref,
                    "source_metadata": post.source_metadata,
                }
            )
        counts[outcome] += 1
        raw_rows.append(
            {
                "id": raw_id,
                "project_id": batch.project_id,
                "import_batch_id": batch.id,
                "record_index": record.index,
                "line_number": record.line_number,
                "payload": record.payload,
                "payload_sha256": p.payload_sha256,
                "content_sha256": sha,
                "source_record_id": key,
                "outcome": outcome,
                "issues": p.issues,
                "content_changed": content_changed,
            }
        )

    raw_records.insert_many(session, raw_rows)  # raw records first: posts reference them
    posts.insert_many(session, post_rows)
    return ChunkResult(
        accepted=counts[RecordOutcome.ACCEPTED],
        duplicate=counts[RecordOutcome.DUPLICATE],
        rejected=counts[RecordOutcome.REJECTED],
    )


def finalize_batch(session: Session, batch_id: uuid.UUID) -> None:
    """Write the batch's record counts, issue counts and ``completed_at``, once.

    The counts are derived from ``raw_records``. Call it only after every chunk is committed.
    The UPDATE leaves an already-loaded
    ``ImportBatch`` stale: refresh it. Does not commit.
    """
    if not import_batches.finalize(session, batch_id):
        raise ImportBatchStateError(_STATE_MESSAGE)


def _preflight(
    session_factory: sessionmaker[Session], batch_id: uuid.UUID
) -> tuple[SourceAdapter, set[int]]:
    """What a run needs before it reads any record: the adapter and the stored indexes."""
    with session_factory.begin() as session:
        batch = session.get(ImportBatch, batch_id)
        if batch is None or not import_batches.is_open(session, batch_id):
            raise ImportBatchStateError(_STATE_MESSAGE)
        try:
            adapter = get_adapter(batch.adapter, batch.adapter_version)
        except UnknownAdapterError:
            raise ImportFileError(FileErrorCode.ADAPTER_UNAVAILABLE) from None
        # Once, before the loop: an empty file yields no chunk, so a per-chunk check alone would
        # let a mismatched batch finalize cleanly.
        verify_batch_adapter(session, batch, adapter)
        return adapter, raw_records.existing_record_indexes(session, batch_id)


def run_import(
    session_factory: sessionmaker[Session],
    batch_id: uuid.UUID,
    records: Iterable[ParsedRecord],
    *,
    on_chunk: Callable[[Session, int], None] | None = None,
    on_finalize: Callable[[Session], None] | None = None,
    max_records: int = MAX_CHUNK_RECORDS,
    max_bytes: int = MAX_CHUNK_BYTES,
) -> None:
    """Import ``records`` in committed chunks, then finalize the batch.

    Owns its transactions: every chunk commits on its own, so after a failure the earlier chunks
    stay and the batch stays unfinalized. Running it again skips the records already stored and
    gives the same outcomes as an uninterrupted run. ``records`` is read once, lazily, and not at
    all when the batch is missing, finalized or does not fit its adapter.

    ``on_chunk(session, stored)`` runs inside each chunk's transaction (an exception rolls the
    chunk back); ``stored`` is the number of records of this batch stored so far, earlier runs
    included. ``on_finalize(session)`` runs inside the finalize transaction, after
    ``finalize_batch``: what it writes commits together with the finalized batch, and an
    exception leaves the batch open. Errors propagate unchanged: the caller must not log
    ``str(exc)`` of a database error (rule 6).
    """
    adapter, done = _preflight(session_factory, batch_id)
    stored = len(done)
    pending = (record for record in records if record.index not in done)
    for chunk in chunk_records(pending, max_records=max_records, max_bytes=max_bytes):
        with session_factory.begin() as session:
            batch = session.get(ImportBatch, batch_id)  # fresh in this session, never stale
            if batch is None:
                raise ImportBatchStateError(_STATE_MESSAGE)
            import_chunk(session, batch=batch, adapter=adapter, records=chunk)
            stored += len(chunk)
            if on_chunk is not None:
                on_chunk(session, stored)
    with session_factory.begin() as session:
        finalize_batch(session, batch_id)
        if on_finalize is not None:
            on_finalize(session)
