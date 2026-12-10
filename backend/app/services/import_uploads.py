"""Create an import from an uploaded file: store it, then commit the batch and its job.

Plan M2-05b1a, ADR 0006. Unlike most services this one **owns its transactions** (like
``run_import``): the file (up to ``max_upload_bytes``) is stored with no database transaction
open, and the batch is committed only after its file is stored, so a worker never sees a batch
without a file. Every check that can refuse the request runs before anything is written. A
database failure after the file is stored leaves an orphan storage object: never referenced, and
storage objects are never deleted (M2-06).

No Redis here: enqueueing names the job function, so it lives in ``app.processing.imports``.
Not yet authorized (pre-M4), like the other M2 services; the data source must belong to the
project, and another project's id gets the same 404 as an unknown one.
"""

import posixpath
import unicodedata
import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from app.core.version import APP_VERSION
from app.ingestion.adapters import UnknownAdapterError, get_adapter
from app.models import (
    DataSource,
    DuplicatePolicy,
    ImportBatch,
    ImportFormat,
    ProcessingJob,
    Project,
    ProjectStatus,
)
from app.repositories import import_batches
from app.services.errors import conflict, not_found, too_large, unavailable
from app.services.jobs import create_import_job
from app.services.projects import check_language_tag
from app.storage import (
    ObjectStorage,
    ObjectTooLargeError,
    ReadableBinary,
    StorageNotConfiguredError,
    new_key,
)

MAX_FILENAME_CHARS = 255
# Bidi controls can make a displayed name read differently from what it is.
_BIDI_CONTROLS = frozenset("؜‎‏‪‫‬‭‮⁦⁧⁨⁩")
# Line and paragraph separators (Zl, Zp) break a displayed name across lines.
_DROPPED_CATEGORIES = frozenset({"Cc", "Cs", "Co", "Cn", "Zl", "Zp"})


def _dropped(ch: str) -> bool:
    return (
        ch in _BIDI_CONTROLS
        or "\U000e0000" <= ch <= "\U000e007f"  # tag characters: invisible text
        or unicodedata.category(ch) in _DROPPED_CATEGORIES
    )


def sanitize_filename(name: str | None) -> str:
    """A display-only name: basename, no control or bidi characters, at most 255 code points.

    ZWJ/ZWNJ and other format characters (``Cf``) stay: Bangla words use them; the invisible
    tag characters (U+E0000–E007F) don't. ``.`` and ``..`` are kept as text: the name is never
    used in a storage path or a log line.
    """
    if not name:
        return ""
    base = posixpath.basename(name.replace("\\", "/"))
    return "".join(ch for ch in base if not _dropped(ch))[:MAX_FILENAME_CHARS]


@dataclass(frozen=True, slots=True)
class CreatedImport:
    batch: ImportBatch
    job: ProcessingJob  # as committed: a worker may have started it since
    same_file_batch_ids: list[uuid.UUID]


def create_import(
    session_factory: sessionmaker[Session],
    storage: ObjectStorage,
    *,
    project_id: uuid.UUID,
    data_source_id: uuid.UUID,
    fmt: ImportFormat,
    language_tag: str | None,
    duplicate_policy: DuplicatePolicy,
    filename: str | None,
    stream: ReadableBinary,
    max_bytes: int,
    request_id: str | None,
) -> CreatedImport:
    with session_factory() as session:
        project = session.get(Project, project_id)
        if project is None:
            raise not_found("project")
        if project.status == ProjectStatus.ARCHIVED:
            raise conflict("project", "archived")
        source = session.get(DataSource, data_source_id)
        if source is None or source.project_id != project.id:
            raise not_found("data_source")
        language = (
            project.default_language
            if not language_tag
            else check_language_tag(language_tag, "language_tag")
        )
        try:
            adapter = get_adapter(source.adapter)
        except UnknownAdapterError:
            raise conflict("adapter", "not available") from None
        adapter_id = source.adapter

    try:
        stored = storage.put(new_key("imports"), stream, max_bytes=max_bytes)
    except ObjectTooLargeError:
        raise too_large("file") from None
    except StorageNotConfiguredError:
        raise unavailable() from None

    with session_factory.begin() as session:
        batch = ImportBatch(
            project_id=project_id,
            data_source_id=data_source_id,
            format=fmt,
            adapter=adapter_id,
            adapter_version=adapter.version,
            app_version=APP_VERSION,
            language_tag=language,
            duplicate_policy=duplicate_policy,
            original_filename=sanitize_filename(filename),
            file_storage_key=stored.key,
            file_sha256=stored.sha256,
            file_byte_size=stored.byte_size,
        )
        session.add(batch)
        session.flush()
        job = create_import_job(session, batch, request_id=request_id)
        same = import_batches.same_file_ids(session, project_id, stored.sha256, exclude=batch.id)
    return CreatedImport(batch, job, same)
