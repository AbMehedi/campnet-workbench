"""Submit an uploaded import: create it, then put its job on the queue (plan M2-05b1a).

The enqueue is best effort (maintainer decision, 2026-12-10): if Redis is down the job stays
``queued`` (committed) and the worker's sweep enqueues it after 10 minutes, so the upload still
succeeds. Only the exception type is logged.
"""

import logging
from typing import Any

from redis import Redis
from sqlalchemy.orm import Session, sessionmaker

from app.processing.jobs import enqueue_job
from app.services.import_uploads import CreatedImport, create_import
from app.storage import ObjectStorage

logger = logging.getLogger(__name__)


def submit_import(
    session_factory: sessionmaker[Session],
    storage: ObjectStorage,
    redis: Redis,
    **fields: Any,
) -> CreatedImport:
    created = create_import(session_factory, storage, **fields)
    try:
        enqueue_job(session_factory, redis, created.job)
    except Exception as exc:
        logger.warning(
            "import enqueue failed",
            extra={
                "processing_job_id": str(created.job.id),
                "import_batch_id": str(created.batch.id),
                "exc_type": type(exc).__name__,
            },
        )
    return created
