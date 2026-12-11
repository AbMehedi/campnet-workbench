"""Import responses (plan M2-05b1a). Never the storage key, a path, a payload or post text."""

import uuid
from datetime import datetime

from pydantic import BaseModel

from app.models import ImportBatch, ProcessingJob
from app.schemas.jobs import JobOut


class ImportCounts(BaseModel):
    records_total: int
    records_accepted: int
    records_duplicate: int
    records_rejected: int
    issue_counts: dict[str, int]


class ImportOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    data_source_id: uuid.UUID
    format: str
    adapter: str
    adapter_version: int
    language_tag: str
    duplicate_policy: str
    original_filename: str
    file_sha256: str
    file_byte_size: int
    created_at: datetime
    completed: bool
    completed_at: datetime | None
    counts: ImportCounts | None  # null until the batch is completed
    records_stored: int  # raw records written so far (or before a failure)
    job: JobOut
    same_file_batch_ids: list[uuid.UUID]  # earlier batches of this project with the same file

    @classmethod
    def build(
        cls,
        batch: ImportBatch,
        job: ProcessingJob,
        *,
        records_stored: int,
        same_file_batch_ids: list[uuid.UUID],
    ) -> ImportOut:
        counts = None
        if batch.completed_at is not None:
            counts = ImportCounts(
                records_total=batch.records_total or 0,
                records_accepted=batch.records_accepted or 0,
                records_duplicate=batch.records_duplicate or 0,
                records_rejected=batch.records_rejected or 0,
                issue_counts=batch.issue_counts or {},
            )
        return cls(
            id=batch.id,
            project_id=batch.project_id,
            data_source_id=batch.data_source_id,
            format=batch.format,
            adapter=batch.adapter,
            adapter_version=batch.adapter_version,
            language_tag=batch.language_tag,
            duplicate_policy=batch.duplicate_policy,
            original_filename=batch.original_filename,
            file_sha256=batch.file_sha256,
            file_byte_size=batch.file_byte_size,
            created_at=batch.created_at,
            completed=batch.completed_at is not None,
            completed_at=batch.completed_at,
            counts=counts,
            records_stored=records_stored,
            job=JobOut.model_validate(job),
            same_file_batch_ids=same_file_batch_ids,
        )
