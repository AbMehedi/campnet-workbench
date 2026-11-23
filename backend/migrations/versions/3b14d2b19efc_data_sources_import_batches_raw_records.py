"""data_sources, import_batches, raw_records (plan M2-implementation step 2, roadmap M2-01)

CHECK values are literals on purpose: never import app enums into migrations. Identifier columns
use COLLATE "C" (ADR 0005). raw_records is append-only: a trigger rejects UPDATE and DELETE
(AGENTS.md rule 4, ADR 0006); TRUNCATE is not affected (statement-level, used by tests).

Revision ID: 3b14d2b19efc
Revises: 6839508a2a5f
Create Date: 2026-11-24 05:08:37.395052
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "3b14d2b19efc"
down_revision: str | Sequence[str] | None = "6839508a2a5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Generic, so later append-only tables can reuse it.
# SQLSTATE 55000: object_not_in_prerequisite_state.
REJECT_MODIFICATION_FUNCTION = """
CREATE FUNCTION campnet_reject_modification() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% on append-only table %', TG_OP, TG_TABLE_NAME
        USING ERRCODE = '55000';
END
$$
"""
RAW_RECORDS_TRIGGER = """
CREATE TRIGGER raw_records_append_only BEFORE UPDATE OR DELETE ON raw_records
FOR EACH ROW EXECUTE FUNCTION campnet_reject_modification()
"""


def _id() -> sa.Column[Any]:
    return sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False)


def _timestamp(name: str) -> sa.Column[Any]:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "data_sources",
        _id(),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), server_default="", nullable=False),
        sa.Column("source_platform", sa.String(length=32, collation="C"), nullable=False),
        sa.Column("adapter", sa.String(length=64, collation="C"), nullable=False),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.CheckConstraint(
            "adapter ~ '^[a-z0-9_]+(\\.[a-z0-9_]+)*$'", name=op.f("ck_data_sources_adapter_format")
        ),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_data_sources_name_not_blank")),
        sa.CheckConstraint(
            "source_platform ~ '^[a-z0-9_]+$'", name=op.f("ck_data_sources_platform_format")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_data_sources_project_id_projects"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_data_sources")),
        sa.UniqueConstraint("id", "project_id", name="uq_data_sources_id_project"),
        sa.UniqueConstraint("project_id", "name", name="uq_data_sources_project_name"),
    )
    op.create_table(
        "import_batches",
        _id(),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("data_source_id", sa.Uuid(), nullable=False),
        sa.Column("uploaded_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("format", sa.String(length=8), nullable=False),
        sa.Column("adapter", sa.String(length=64, collation="C"), nullable=False),
        sa.Column("adapter_version", sa.Integer(), nullable=False),
        sa.Column("app_version", sa.String(length=64), nullable=False),
        sa.Column("language_tag", sa.String(length=35), nullable=False),
        sa.Column(
            "duplicate_policy", sa.String(length=32), server_default="skip_existing", nullable=False
        ),
        sa.Column("original_filename", sa.String(length=255), server_default="", nullable=False),
        sa.Column("file_storage_key", sa.String(length=128, collation="C"), nullable=False),
        sa.Column("file_sha256", sa.CHAR(length=64, collation="C"), nullable=False),
        sa.Column("file_byte_size", sa.BigInteger(), nullable=False),
        sa.Column("records_total", sa.Integer(), nullable=True),
        sa.Column("records_accepted", sa.Integer(), nullable=True),
        sa.Column("records_duplicate", sa.Integer(), nullable=True),
        sa.Column("records_rejected", sa.Integer(), nullable=True),
        sa.Column("issue_counts", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        _timestamp("created_at"),
        sa.CheckConstraint(
            "app_version ~ '[^[:space:]]'", name=op.f("ck_import_batches_app_version_not_blank")
        ),
        sa.CheckConstraint(
            "duplicate_policy IN ('skip_existing')", name=op.f("ck_import_batches_duplicate_policy")
        ),
        sa.CheckConstraint(
            "file_sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_import_batches_file_sha256")
        ),
        sa.CheckConstraint(
            "file_storage_key ~ '^imports/[0-9a-f]{32}$'",
            name=op.f("ck_import_batches_file_storage_key"),
        ),
        sa.CheckConstraint("format IN ('json', 'jsonl')", name=op.f("ck_import_batches_format")),
        sa.CheckConstraint(
            "language_tag ~ '[^[:space:]]'", name=op.f("ck_import_batches_language_tag_not_blank")
        ),
        sa.CheckConstraint(
            "adapter_version > 0", name=op.f("ck_import_batches_adapter_version_positive")
        ),
        sa.CheckConstraint(
            "completed_at IS NULL AND records_total IS NULL AND records_accepted IS NULL "
            "AND records_duplicate IS NULL AND records_rejected IS NULL AND issue_counts IS NULL "
            "OR completed_at IS NOT NULL AND records_total IS NOT NULL "
            "AND records_accepted IS NOT NULL AND records_duplicate IS NOT NULL "
            "AND records_rejected IS NOT NULL AND issue_counts IS NOT NULL",
            name=op.f("ck_import_batches_results_all_or_none"),
        ),
        sa.CheckConstraint("file_byte_size >= 0", name=op.f("ck_import_batches_file_byte_size")),
        sa.CheckConstraint(
            "issue_counts IS NULL OR jsonb_typeof(issue_counts) = 'object'",
            name=op.f("ck_import_batches_issue_counts_object"),
        ),
        sa.CheckConstraint(
            "records_accepted >= 0 AND records_duplicate >= 0 AND records_rejected >= 0 "
            "AND records_total = records_accepted + records_duplicate + records_rejected",
            name=op.f("ck_import_batches_record_counts"),
        ),
        sa.ForeignKeyConstraint(
            ["data_source_id", "project_id"],
            ["data_sources.id", "data_sources.project_id"],
            name="fk_import_batches_data_source_project",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_import_batches_project_id_projects"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["uploaded_by_user_id"],
            ["users.id"],
            name=op.f("fk_import_batches_uploaded_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_batches")),
        sa.UniqueConstraint("file_storage_key", name="uq_import_batches_file_storage_key"),
        sa.UniqueConstraint("id", "project_id", name="uq_import_batches_id_project"),
    )
    op.create_index(
        "ix_import_batches_project_file_sha256",
        "import_batches",
        ["project_id", "file_sha256"],
        unique=False,
    )
    op.create_index(
        "ix_import_batches_project_newest", "import_batches", ["project_id", "id"], unique=False
    )
    op.create_table(
        "raw_records",
        _id(),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("import_batch_id", sa.Uuid(), nullable=False),
        sa.Column("record_index", sa.Integer(), nullable=False),
        sa.Column("line_number", sa.Integer(), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("payload_sha256", sa.CHAR(length=64, collation="C"), nullable=True),
        sa.Column("content_sha256", sa.CHAR(length=64, collation="C"), nullable=True),
        sa.Column("source_record_id", sa.String(length=256, collation="C"), nullable=True),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column(
            "issues",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("content_changed", sa.Boolean(), nullable=True),
        _timestamp("created_at"),
        sa.CheckConstraint(
            "(outcome = 'duplicate') = (content_changed IS NOT NULL)",
            name=op.f("ck_raw_records_content_changed"),
        ),
        sa.CheckConstraint(
            "content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_raw_records_content_sha256"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(issues) = 'array'", name=op.f("ck_raw_records_issues_array")
        ),
        sa.CheckConstraint(
            "CASE WHEN outcome <> 'rejected' THEN true "
            "WHEN jsonb_typeof(issues) <> 'array' THEN false "
            "ELSE jsonb_array_length(issues) > 0 END",
            name=op.f("ck_raw_records_rejected_has_issues"),
        ),
        sa.CheckConstraint(
            "outcome = 'rejected' OR (source_record_id IS NOT NULL AND content_sha256 IS NOT NULL)",
            name=op.f("ck_raw_records_kept_has_identity"),
        ),
        sa.CheckConstraint(
            "outcome <> 'rejected' OR content_sha256 IS NULL",
            name=op.f("ck_raw_records_rejected_has_no_content"),
        ),
        sa.CheckConstraint(
            "outcome = 'rejected' OR payload IS NOT NULL",
            name=op.f("ck_raw_records_kept_has_payload"),
        ),
        sa.CheckConstraint(
            "outcome IN ('accepted', 'duplicate', 'rejected')", name=op.f("ck_raw_records_outcome")
        ),
        sa.CheckConstraint(
            "payload IS NULL OR jsonb_typeof(payload) = 'object'",
            name=op.f("ck_raw_records_payload"),
        ),
        sa.CheckConstraint(
            "payload_sha256 IS NULL OR payload_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_raw_records_payload_sha256"),
        ),
        sa.CheckConstraint(
            "(payload IS NULL) = (payload_sha256 IS NULL)", name=op.f("ck_raw_records_payload_hash")
        ),
        sa.CheckConstraint(
            "line_number IS NULL OR line_number > 0", name=op.f("ck_raw_records_line_number")
        ),
        sa.CheckConstraint("record_index >= 0", name=op.f("ck_raw_records_record_index")),
        sa.ForeignKeyConstraint(
            ["import_batch_id", "project_id"],
            ["import_batches.id", "import_batches.project_id"],
            name="fk_raw_records_import_batch_project",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_raw_records")),
        sa.UniqueConstraint("import_batch_id", "record_index", name="uq_raw_records_batch_index"),
        sa.UniqueConstraint("id", "project_id", name="uq_raw_records_id_project"),
    )
    op.execute(REJECT_MODIFICATION_FUNCTION)
    op.execute(RAW_RECORDS_TRIGGER)


def downgrade() -> None:
    op.execute("DROP TRIGGER raw_records_append_only ON raw_records")
    op.execute("DROP FUNCTION campnet_reject_modification()")
    op.drop_table("raw_records")
    op.drop_index("ix_import_batches_project_newest", table_name="import_batches")
    op.drop_index("ix_import_batches_project_file_sha256", table_name="import_batches")
    op.drop_table("import_batches")
    op.drop_table("data_sources")
