"""processing_jobs (plan M2-05a1, roadmap M2-05a1, ADR 0006 §7)

CHECK values are literals on purpose: never import app enums into migrations. Not append-only:
jobs are operational state, updated by the conditional transitions in repositories/jobs.py.
M2-08 (media download) must rewrite both ck_processing_jobs_job_type and
ck_processing_jobs_import_target when it adds a job type.

Revision ID: a5e1c0f3b7d2
Revises: c324ccaf15e2
Create Date: 2026-12-10 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a5e1c0f3b7d2"
down_revision: str | Sequence[str] | None = "c324ccaf15e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _ts(name: str) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def upgrade() -> None:
    op.create_table(
        "processing_jobs",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("job_type", sa.String(length=32), nullable=False),
        sa.Column("import_batch_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="queued", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default=sa.text("3"), nullable=False),
        sa.Column("progress_done", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("progress_total", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=64, collation="C"), nullable=True),
        sa.Column("requested_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("request_id", sa.String(length=128, collation="C"), nullable=True),
        _ts("enqueued_at"),
        _ts("started_at"),
        _ts("heartbeat_at"),
        _ts("finished_at"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("job_type IN ('import')", name=op.f("ck_processing_jobs_job_type")),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')",
            name=op.f("ck_processing_jobs_status"),
        ),
        sa.CheckConstraint(
            "(job_type = 'import') = (import_batch_id IS NOT NULL)",
            name=op.f("ck_processing_jobs_import_target"),
        ),
        sa.CheckConstraint(
            "max_attempts > 0 AND attempts >= 0 AND attempts <= max_attempts",
            name=op.f("ck_processing_jobs_attempts"),
        ),
        sa.CheckConstraint(
            "status <> 'queued' OR attempts < max_attempts",
            name=op.f("ck_processing_jobs_queued_can_start"),
        ),
        sa.CheckConstraint(
            "status = 'queued' OR attempts >= 1", name=op.f("ck_processing_jobs_started_attempt")
        ),
        sa.CheckConstraint(
            "progress_done >= 0 AND (progress_total IS NULL OR progress_total >= 0)",
            name=op.f("ck_processing_jobs_progress"),
        ),
        sa.CheckConstraint(
            "error_code IS NULL OR error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'",
            name=op.f("ck_processing_jobs_error_code"),
        ),
        sa.CheckConstraint(
            "status <> 'failed' OR error_code IS NOT NULL",
            name=op.f("ck_processing_jobs_failed_has_code"),
        ),
        sa.CheckConstraint(
            "status <> 'succeeded' OR error_code IS NULL",
            name=op.f("ck_processing_jobs_succeeded_no_code"),
        ),
        sa.CheckConstraint(
            "status <> 'running' OR (started_at IS NOT NULL AND heartbeat_at IS NOT NULL)",
            name=op.f("ck_processing_jobs_running_fields"),
        ),
        sa.CheckConstraint(
            "(status IN ('succeeded', 'failed')) = (finished_at IS NOT NULL)",
            name=op.f("ck_processing_jobs_finished"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_processing_jobs_project_id_projects"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["requested_by_user_id"],
            ["users.id"],
            name=op.f("fk_processing_jobs_requested_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["import_batch_id", "project_id"],
            ["import_batches.id", "import_batches.project_id"],
            name="fk_processing_jobs_import_batch_project",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_processing_jobs")),
        sa.UniqueConstraint("import_batch_id", name="uq_processing_jobs_import_batch_id"),
    )
    op.create_index("ix_processing_jobs_project_newest", "processing_jobs", ["project_id", "id"])
    op.create_index(
        "ix_processing_jobs_queued",
        "processing_jobs",
        [sa.text("coalesce(enqueued_at, created_at)")],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_processing_jobs_running",
        "processing_jobs",
        ["heartbeat_at"],
        postgresql_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    op.drop_index("ix_processing_jobs_running", table_name="processing_jobs")
    op.drop_index("ix_processing_jobs_queued", table_name="processing_jobs")
    op.drop_index("ix_processing_jobs_project_newest", table_name="processing_jobs")
    op.drop_table("processing_jobs")
