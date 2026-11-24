"""Import batches and raw records (design §4.1, §5.1; plan M2 §4 step 2, ADR 0006).

- ``import_batches``: one uploaded export file. The file itself is kept byte-exact in private
  storage (``file_storage_key``, ``file_sha256``). Result counts are written once, when the
  import job finishes.
- ``raw_records``: one row per record of every batch, written once with its outcome and never
  changed. A database trigger rejects UPDATE and DELETE (rule 4).
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import created_at_column, not_blank, one_of, uuid_pk


class ImportFormat(StrEnum):
    JSON = "json"
    JSONL = "jsonl"


class DuplicatePolicy(StrEnum):
    SKIP_EXISTING = "skip_existing"


class RecordOutcome(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    REJECTED = "rejected"


# Nullable JSONB columns use none_as_null=True: otherwise SQLAlchemy stores Python None as the
# JSON value null, not SQL NULL, and "IS NULL" checks never see it.

SHA256_PATTERN = "^[0-9a-f]{64}$"
IMPORT_KEY_PATTERN = "^imports/[0-9a-f]{32}$"
_COUNTS = ("records_total", "records_accepted", "records_duplicate", "records_rejected")
_RESULT_FIELDS = ("completed_at", *_COUNTS, "issue_counts")


def _hash_or_null(column: str) -> str:
    return f"{column} IS NULL OR {column} ~ '{SHA256_PATTERN}'"


class ImportBatch(Base):
    __tablename__ = "import_batches"
    __table_args__ = (
        CheckConstraint(one_of("format", ImportFormat), name="format"),
        CheckConstraint(one_of("duplicate_policy", DuplicatePolicy), name="duplicate_policy"),
        CheckConstraint("adapter_version > 0", name="adapter_version_positive"),
        CheckConstraint(not_blank("app_version"), name="app_version_not_blank"),
        CheckConstraint(not_blank("language_tag"), name="language_tag_not_blank"),
        CheckConstraint(f"file_storage_key ~ '{IMPORT_KEY_PATTERN}'", name="file_storage_key"),
        CheckConstraint(f"file_sha256 ~ '{SHA256_PATTERN}'", name="file_sha256"),
        CheckConstraint("file_byte_size >= 0", name="file_byte_size"),
        # Results are written once, all together, when the job finishes.
        CheckConstraint(
            " AND ".join(f"{c} IS NULL" for c in _RESULT_FIELDS)
            + " OR "
            + " AND ".join(f"{c} IS NOT NULL" for c in _RESULT_FIELDS),
            name="results_all_or_none",
        ),
        CheckConstraint(
            "issue_counts IS NULL OR jsonb_typeof(issue_counts) = 'object'",
            name="issue_counts_object",
        ),
        CheckConstraint(
            "records_accepted >= 0 AND records_duplicate >= 0 AND records_rejected >= 0 "
            "AND records_total = records_accepted + records_duplicate + records_rejected",
            name="record_counts",
        ),
        # The data source must belong to the batch's project.
        ForeignKeyConstraint(
            ["data_source_id", "project_id"],
            ["data_sources.id", "data_sources.project_id"],
            name="fk_import_batches_data_source_project",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("file_storage_key", name="uq_import_batches_file_storage_key"),
        # Target of composite FKs that keep child rows in the batch's own project.
        UniqueConstraint("id", "project_id", name="uq_import_batches_id_project"),
        Index("ix_import_batches_project_newest", "project_id", "id"),
        Index("ix_import_batches_project_file_sha256", "project_id", "file_sha256"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False
    )
    data_source_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    # NULL until authentication exists (M4-01); imports run dev/test-only before that (ADR 0006).
    uploaded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    format: Mapped[str] = mapped_column(String(8), nullable=False)
    adapter: Mapped[str] = mapped_column(String(64, collation="C"), nullable=False)
    adapter_version: Mapped[int] = mapped_column(Integer, nullable=False)
    app_version: Mapped[str] = mapped_column(String(64), nullable=False)
    language_tag: Mapped[str] = mapped_column(String(35), nullable=False)
    duplicate_policy: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=DuplicatePolicy.SKIP_EXISTING,
        server_default=DuplicatePolicy.SKIP_EXISTING,
    )
    # Sanitized display value only: never used in storage paths or logs.
    original_filename: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", server_default=""
    )
    file_storage_key: Mapped[str] = mapped_column(String(128, collation="C"), nullable=False)
    file_sha256: Mapped[str] = mapped_column(CHAR(64, collation="C"), nullable=False)
    file_byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    records_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    records_accepted: Mapped[int | None] = mapped_column(Integer, nullable=True)
    records_duplicate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    records_rejected: Mapped[int | None] = mapped_column(Integer, nullable=True)
    issue_counts: Mapped[dict[str, int] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = created_at_column()


class RawRecord(Base):
    __tablename__ = "raw_records"
    __table_args__ = (
        CheckConstraint(one_of("outcome", RecordOutcome), name="outcome"),
        CheckConstraint("record_index >= 0", name="record_index"),
        CheckConstraint("line_number IS NULL OR line_number > 0", name="line_number"),
        CheckConstraint(_hash_or_null("payload_sha256"), name="payload_sha256"),
        CheckConstraint(_hash_or_null("content_sha256"), name="content_sha256"),
        CheckConstraint("(payload IS NULL) = (payload_sha256 IS NULL)", name="payload_hash"),
        CheckConstraint("payload IS NULL OR jsonb_typeof(payload) = 'object'", name="payload"),
        CheckConstraint("jsonb_typeof(issues) = 'array'", name="issues_array"),
        # CASE: jsonb_array_length raises on a non-array, so don't rely on CHECK evaluation order.
        CheckConstraint(
            "CASE WHEN outcome <> 'rejected' THEN true "
            "WHEN jsonb_typeof(issues) <> 'array' THEN false "
            "ELSE jsonb_array_length(issues) > 0 END",
            name="rejected_has_issues",
        ),
        CheckConstraint("outcome = 'rejected' OR payload IS NOT NULL", name="kept_has_payload"),
        # Accepted/duplicate records carry the identity key and the content fingerprint that
        # duplicate detection and content_changed depend on; rejected ones have no fingerprint.
        CheckConstraint(
            "outcome = 'rejected' OR (source_record_id IS NOT NULL AND content_sha256 IS NOT NULL)",
            name="kept_has_identity",
        ),
        CheckConstraint(
            "outcome <> 'rejected' OR content_sha256 IS NULL", name="rejected_has_no_content"
        ),
        CheckConstraint(
            "(outcome = 'duplicate') = (content_changed IS NOT NULL)", name="content_changed"
        ),
        UniqueConstraint("import_batch_id", "record_index", name="uq_raw_records_batch_index"),
        # The batch must belong to the record's project (decided 2026-11-24, ADR 0006).
        ForeignKeyConstraint(
            ["import_batch_id", "project_id"],
            ["import_batches.id", "import_batches.project_id"],
            name="fk_raw_records_import_batch_project",
            ondelete="RESTRICT",
        ),
        # Target for posts: a post can only reference a raw record of its own project that
        # carries the post's own source_record_id.
        UniqueConstraint(
            "id", "project_id", "source_record_id", name="uq_raw_records_id_project_source_id"
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    import_batch_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    # 0-based position among records (JSON array element / non-blank JSONL line).
    record_index: Mapped[int] = mapped_column(Integer, nullable=False)
    line_number: Mapped[int | None] = mapped_column(Integer, nullable=True)  # JSONL only, 1-based
    # NULL only when the record could not be parsed or stored (e.g. \u0000, lone surrogates).
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    payload_sha256: Mapped[str | None] = mapped_column(CHAR(64, collation="C"), nullable=True)
    content_sha256: Mapped[str | None] = mapped_column(CHAR(64, collation="C"), nullable=True)
    source_record_id: Mapped[str | None] = mapped_column(String(256, collation="C"), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # [{"code", "field", "severity"}]: stable codes only, never record values.
    issues: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    content_changed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = created_at_column()
