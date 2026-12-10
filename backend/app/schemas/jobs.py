"""Processing-job responses (plan M2-05b1a). Never RQ ids or other queue internals."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_type: str
    import_batch_id: uuid.UUID | None
    status: str
    attempts: int
    max_attempts: int
    progress_done: int
    progress_total: int | None
    error_code: str | None
    enqueued_at: datetime | None
    started_at: datetime | None
    heartbeat_at: datetime | None
    finished_at: datetime | None
    created_at: datetime
