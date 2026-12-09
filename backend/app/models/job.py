"""Processing jobs (plan M2-05a1, ADR 0006 §7, design §3.3, §14.3).

Operational state of background work (imports now; media downloads and OCR later): status,
attempts, progress, heartbeat and a stable error code. Not append-only: the research record
lives in ``import_batches`` / ``raw_records``. Transition times are written by SQL
``clock_timestamp()`` in ``repositories/jobs.py``, never by the app's clock.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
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
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import created_at_column, one_of, updated_at_column, uuid_pk


class JobType(StrEnum):
    IMPORT = "import"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


ERROR_CODE_PATTERN = "^[A-Z][A-Z0-9_]{0,63}$"
DEFAULT_MAX_ATTEMPTS = 3


class ProcessingJob(Base):
    __tablename__ = "processing_jobs"
    __table_args__ = (
        CheckConstraint(one_of("job_type", JobType), name="job_type"),
        CheckConstraint(one_of("status", JobStatus), name="status"),
        CheckConstraint(
            "(job_type = 'import') = (import_batch_id IS NOT NULL)", name="import_target"
        ),
        CheckConstraint(
            "max_attempts > 0 AND attempts >= 0 AND attempts <= max_attempts", name="attempts"
        ),
        # A queued job can always be started, so no sweep returns it forever.
        CheckConstraint("status <> 'queued' OR attempts < max_attempts", name="queued_can_start"),
        CheckConstraint("status = 'queued' OR attempts >= 1", name="started_attempt"),
        CheckConstraint(
            "progress_done >= 0 AND (progress_total IS NULL OR progress_total >= 0)",
            name="progress",
        ),
        CheckConstraint(
            f"error_code IS NULL OR error_code ~ '{ERROR_CODE_PATTERN}'", name="error_code"
        ),
        CheckConstraint("status <> 'failed' OR error_code IS NOT NULL", name="failed_has_code"),
        CheckConstraint("status <> 'succeeded' OR error_code IS NULL", name="succeeded_no_code"),
        CheckConstraint(
            "status <> 'running' OR (started_at IS NOT NULL AND heartbeat_at IS NOT NULL)",
            name="running_fields",
        ),
        CheckConstraint(
            "(status IN ('succeeded', 'failed')) = (finished_at IS NOT NULL)", name="finished"
        ),
        # The batch must belong to the job's project.
        ForeignKeyConstraint(
            ["import_batch_id", "project_id"],
            ["import_batches.id", "import_batches.project_id"],
            name="fk_processing_jobs_import_batch_project",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("import_batch_id", name="uq_processing_jobs_import_batch_id"),
        Index("ix_processing_jobs_project_newest", "project_id", "id"),
        # The unstarted-job sweep.
        Index(
            "ix_processing_jobs_queued",
            text("coalesce(enqueued_at, created_at)"),
            postgresql_where=text("status = 'queued'"),
        ),
        # The lost-worker sweep.
        Index(
            "ix_processing_jobs_running",
            "heartbeat_at",
            postgresql_where=text("status = 'running'"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False
    )
    job_type: Mapped[str] = mapped_column(String(32), nullable=False)
    import_batch_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=JobStatus.QUEUED, server_default=JobStatus.QUEUED
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_MAX_ATTEMPTS,
        server_default=text(str(DEFAULT_MAX_ATTEMPTS)),
    )
    progress_done: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    progress_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64, collation="C"), nullable=True)
    # NULL until authentication exists (M4-01).
    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    request_id: Mapped[str | None] = mapped_column(String(128, collation="C"), nullable=True)
    # Last (re)queued or claimed for enqueue; NULL until the first claim.
    enqueued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
