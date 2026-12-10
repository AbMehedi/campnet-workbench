"""The import job: one stored file into one import batch (plan M2-05a2, M2 plan Step 8).

Three passes over the stored file: its SHA-256 against the batch, the parser's pre-pass (so a
broken file fails before anything is written), then ``run_import`` in committed chunks. Every
transition is fenced by the attempt number; one that matches nothing raises ``JobLostError``.
Nothing here logs or raises record values, file names or storage keys (AGENTS.md rule 6).
"""

import hashlib
import logging
import time
import uuid
from collections.abc import Callable

from sqlalchemy.orm import Session, sessionmaker

from app.ingestion.issues import FileErrorCode, ImportFileError
from app.ingestion.parsers import ByteReader, count_jsonl_records, iter_records, validate_json_array
from app.models import ImportBatch, ImportFormat, ProcessingJob
from app.processing.errors import JobLostError
from app.services import jobs
from app.services.imports import run_import
from app.storage import ObjectStorage

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_S = 30.0  # during the long reads; the sweep calls a job lost after 5 min
_HASH_READ_BYTES = 1 << 20


class HeartbeatReader:
    """Wraps a stream; ``beat()`` runs on ``read`` at most once per ``interval`` seconds."""

    def __init__(
        self,
        stream: ByteReader,
        beat: Callable[[], None],
        *,
        interval: float = HEARTBEAT_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._stream = stream
        self._beat = beat
        self._interval = interval
        self._clock = clock
        self._last = clock()

    def read(self, size: int = -1, /) -> bytes:
        now = self._clock()
        if now - self._last >= self._interval:
            self._beat()
            self._last = now
        return self._stream.read(size)


def run(
    session_factory: sessionmaker[Session],
    storage: ObjectStorage,
    job_id: uuid.UUID,
    attempt: int,
) -> None:
    with session_factory() as session:
        job = session.get(ProcessingJob, job_id)
        batch = session.get(ImportBatch, job.import_batch_id) if job is not None else None
        if batch is None:
            raise LookupError("import job without a batch")  # schema forbids it: INTERNAL_ERROR
        batch_id, key, fmt = batch.id, batch.file_storage_key, ImportFormat(batch.format)
        expected_sha256 = batch.file_sha256

    def beat_between_chunks() -> None:
        # Before the first chunk of this attempt: progress is still 0 (start reset it).
        with session_factory.begin() as session:
            if not jobs.heartbeat(session, job_id, attempt, 0):
                raise JobLostError()

    with storage.open(key) as stream:
        if _sha256(HeartbeatReader(stream, beat_between_chunks)) != expected_sha256:
            raise ImportFileError(FileErrorCode.FILE_INTEGRITY_ERROR)

    with storage.open(key) as stream:
        reader = HeartbeatReader(stream, beat_between_chunks)
        if fmt is ImportFormat.JSON:
            total = validate_json_array(reader)
        else:
            total = count_jsonl_records(reader)
    with session_factory.begin() as session:
        if not jobs.set_progress_total(session, job_id, attempt, total):
            raise JobLostError()

    def on_chunk(session: Session, stored: int) -> None:
        if not jobs.heartbeat(session, job_id, attempt, stored):
            raise JobLostError()

    counts: dict[str, object] = {}

    def on_finalize(session: Session) -> None:
        # Full progress even when no chunk ran (empty file, or all records stored earlier).
        if not jobs.heartbeat(session, job_id, attempt, total):
            raise JobLostError()
        if jobs.succeed(session, job_id, attempt) is None:
            raise JobLostError()
        # Read here, in the same transaction: after the commit the job is succeeded, and a
        # failing read must not turn into a failure of a finished job.
        done = session.get(ImportBatch, batch_id, populate_existing=True)
        if done is not None:
            counts.update(
                records_total=done.records_total,
                records_accepted=done.records_accepted,
                records_duplicate=done.records_duplicate,
                records_rejected=done.records_rejected,
            )

    with storage.open(key) as stream:
        run_import(
            session_factory,
            batch_id,
            iter_records(stream, fmt),
            on_chunk=on_chunk,
            on_finalize=on_finalize,
        )

    logger.info(
        "import finished",
        extra={
            "processing_job_id": str(job_id),
            "import_batch_id": str(batch_id),
            "attempt": attempt,
        }
        | counts,
    )


def _sha256(stream: ByteReader) -> str:
    digest = hashlib.sha256()
    while chunk := stream.read(_HASH_READ_BYTES):
        digest.update(chunk)
    return digest.hexdigest()
