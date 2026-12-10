"""Import upload (plan M2-05b1a). Mounted only in development and test (ADR 0006 §6).

HTTP only: the size and media-type checks run before the body is read
(``core/upload_limit.py``); the rules live in ``services/import_uploads.py``.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile, status
from redis import Redis
from sqlalchemy.orm import Session, sessionmaker

from app.api.actor import Actor, get_current_actor
from app.api.deps import get_app_settings, get_redis, get_session_factory, get_storage_dep
from app.core.config import Settings
from app.core.logging import request_id_var
from app.models import DuplicatePolicy, ImportFormat
from app.processing.imports import submit_import
from app.schemas.imports import ImportOut
from app.storage import ObjectStorage

router = APIRouter(tags=["imports"])


@router.post(
    "/projects/{project_id}/imports",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Upload an export file and queue its import (development/test only)",
)
def upload_import(
    project_id: uuid.UUID,
    response: Response,
    file: Annotated[UploadFile, File(description="The JSON or JSONL export")],
    data_source_id: Annotated[uuid.UUID, Form()],
    format: Annotated[ImportFormat, Form()],
    actor: Annotated[Actor, Depends(get_current_actor)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    session_factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
    storage: Annotated[ObjectStorage, Depends(get_storage_dep)],
    redis: Annotated[Redis, Depends(get_redis)],
    language_tag: Annotated[
        str | None, Form(description="BCP 47; default: the project's language")
    ] = None,
    duplicate_policy: Annotated[DuplicatePolicy, Form()] = DuplicatePolicy.SKIP_EXISTING,
) -> ImportOut:
    created = submit_import(
        session_factory,
        storage,
        redis,
        project_id=project_id,
        data_source_id=data_source_id,
        fmt=format,
        language_tag=language_tag,
        duplicate_policy=duplicate_policy,
        filename=file.filename,
        stream=file.file,
        max_bytes=settings.max_upload_bytes,
        request_id=request_id_var.get(),
    )
    response.headers["Location"] = f"/api/v1/imports/{created.batch.id}"
    return ImportOut.build(
        created.batch,
        created.job,
        records_stored=0,
        same_file_batch_ids=created.same_file_batch_ids,
    )
