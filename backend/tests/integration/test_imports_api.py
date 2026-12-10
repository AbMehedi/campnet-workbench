"""The upload API end to end (plan M2-05b1a): HTTP → storage → batch + job → RQ worker.

Synthetic data only. The app uses the real ``get_db``/session factory (the worker must see
committed rows), ``LocalStorage(tmp_path)`` for both the app and the worker, and the test Redis.
GET endpoints come in M2-05b1b, so results are read from the database here.
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from redis import Redis
from rq import Queue
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app.api.deps import get_redis, get_storage_dep
from app.core.config import Settings
from app.core.logging import JsonFormatter
from app.main import create_app
from app.models import (
    DataSource,
    ImportBatch,
    JobStatus,
    Post,
    ProcessingJob,
    Project,
    ProjectStatus,
    RawRecord,
    RecordOutcome,
)
from app.processing import jobs as pj
from app.processing.queues import DEFAULT_QUEUE
from app.repositories import import_batches
from app.services.data_sources import create_data_source
from app.services.projects import create_project
from app.storage import LocalStorage, StorageError, StorageNotConfiguredError
from app.worker import CorrelatedSimpleWorker
from tests.integration.helpers import Factory, _hex32
from tests.support.apify_records import MIXED_TEXT
from tests.support.fixtures import SMALL_JSON, SMALL_JSONL, open_fixture

Client = Callable[..., TestClient]


@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalStorage:
    local = LocalStorage(tmp_path)
    monkeypatch.setattr(pj, "get_storage", lambda: local)  # the worker reads the same files
    return local


@pytest.fixture
def make_client(
    test_settings: Settings,
    committed_sessionmaker: Factory,
    storage: LocalStorage,
    redis_client: Redis,
) -> Iterator[Client]:
    """App clients on the real session factory; ``**settings`` override ``test_settings``."""
    clients: list[TestClient] = []

    def make(redis: Redis | None = None, **settings: Any) -> TestClient:
        app = create_app(test_settings.model_copy(update=settings))
        app.dependency_overrides[get_storage_dep] = lambda: storage
        app.dependency_overrides[get_redis] = lambda: redis or redis_client
        client = TestClient(app, raise_server_exceptions=False)
        clients.append(client.__enter__())
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client: Client) -> TestClient:
    return make_client()


def _project(sm: Factory, *, adapter: str = "apify.facebook_posts") -> tuple[uuid.UUID, uuid.UUID]:
    slug = f"proj-{_hex32()[:8]}"
    with sm.begin() as session:
        project = create_project(session, slug=slug, name="Synthetic", default_language="bn")
        session.flush()
        if adapter == "apify.facebook_posts":
            source = create_data_source(session, project_slug=slug, name="Src", adapter=adapter)
        else:  # bypass the service's registry check: an adapter that is gone
            source = DataSource(
                project_id=project.id, name="Src", source_platform="facebook", adapter=adapter
            )
            session.add(source)
        session.flush()
        return project.id, source.id


def _fixture() -> bytes:
    with open_fixture(SMALL_JSONL) as stream:
        return stream.read()


def _upload(
    client: TestClient,
    project_id: uuid.UUID | str,
    source_id: uuid.UUID | str,
    content: bytes,
    *,
    name: str = "export.jsonl",
    **form: str,
) -> Any:
    data = {"data_source_id": str(source_id), "format": "jsonl"} | form
    return client.post(
        f"/api/v1/projects/{project_id}/imports",
        files={"file": (name, content, "application/octet-stream")},
        data=data,
    )


def _work(redis: Redis) -> None:
    CorrelatedSimpleWorker([Queue(DEFAULT_QUEUE, connection=redis)], connection=redis).work(
        burst=True
    )


def _row[T](sm: Factory, model: type[T], id_: str | uuid.UUID) -> T:
    with sm() as session:
        row = session.get(model, uuid.UUID(str(id_)), populate_existing=True)
        assert row is not None
        return row


def _count(sm: Factory, model: type[Any]) -> int:
    with sm() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def _nothing_written(sm: Factory, root: Path) -> None:
    assert _files(root) == []
    assert _count(sm, ImportBatch) == 0 and _count(sm, ProcessingJob) == 0


def test_upload_creates_a_batch_and_job_that_the_worker_imports(
    committed_sessionmaker: Factory, client: TestClient, redis_client: Redis, tmp_path: Path
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)
    content = _fixture()
    resp = _upload(client, project_id, source_id, content, name="../dir/ভাষা‮.jsonl")

    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert resp.headers["location"] == f"/api/v1/imports/{body['id']}"
    assert body["project_id"] == str(project_id) and body["data_source_id"] == str(source_id)
    assert (body["format"], body["adapter"], body["adapter_version"]) == (
        "jsonl",
        "apify.facebook_posts",
        1,
    )
    assert (body["language_tag"], body["duplicate_policy"]) == ("bn", "skip_existing")
    assert body["original_filename"] == "ভাষা.jsonl"
    assert body["file_sha256"] == hashlib.sha256(content).hexdigest()
    assert body["file_byte_size"] == len(content)
    assert (body["completed"], body["counts"], body["records_stored"]) == (False, None, 0)
    assert body["same_file_batch_ids"] == []
    assert body["job"]["status"] == "queued" and body["job"]["import_batch_id"] == body["id"]
    # Response safety (rule 6): no storage key, path or post text.
    batch = _row(sm, ImportBatch, body["id"])
    for secret in (batch.file_storage_key, str(tmp_path), MIXED_TEXT):
        assert secret not in resp.text
    assert batch.uploaded_by_user_id is None
    job = _row(sm, ProcessingJob, body["job"]["id"])
    assert job.request_id == resp.headers["x-request-id"]
    assert job.enqueued_at is not None and job.requested_by_user_id is None

    _work(redis_client)
    assert _row(sm, ProcessingJob, job.id).status == JobStatus.SUCCEEDED
    done = _row(sm, ImportBatch, body["id"])
    assert (done.records_total, done.records_accepted, done.records_rejected) == (6, 6, 0)
    assert _count(sm, Post) == 6


def test_the_stored_file_is_byte_exact(
    committed_sessionmaker: Factory, client: TestClient, storage: LocalStorage
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)
    content = _fixture()
    body = _upload(client, project_id, source_id, content).json()
    batch = _row(sm, ImportBatch, body["id"])
    with storage.open(batch.file_storage_key) as stream:
        stored = stream.read()
    assert stored == content
    assert hashlib.sha256(stored).hexdigest() == batch.file_sha256


def test_uploading_the_same_file_again_gives_only_duplicates(
    committed_sessionmaker: Factory, client: TestClient, redis_client: Redis
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)
    first = _upload(client, project_id, source_id, _fixture()).json()
    _work(redis_client)
    again = _upload(client, project_id, source_id, _fixture()).json()
    assert again["same_file_batch_ids"] == [first["id"]]
    _work(redis_client)

    done = _row(sm, ImportBatch, again["id"])
    assert (done.records_total, done.records_duplicate, done.records_accepted) == (6, 6, 0)
    assert _count(sm, Post) == 6  # the M2 exit criterion: nothing new
    with sm() as session:
        outcomes = session.scalars(
            select(RawRecord.outcome).where(RawRecord.import_batch_id == uuid.UUID(again["id"]))
        ).all()
    assert set(outcomes) == {RecordOutcome.DUPLICATE}


def test_an_empty_file_imports_with_zero_counts(
    committed_sessionmaker: Factory, client: TestClient, redis_client: Redis
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)
    body = _upload(client, project_id, source_id, b"").json()
    assert body["file_byte_size"] == 0
    _work(redis_client)
    assert _row(sm, ProcessingJob, body["job"]["id"]).status == JobStatus.SUCCEEDED
    assert _row(sm, ImportBatch, body["id"]).records_total == 0


def test_a_malformed_file_is_accepted_then_fails_in_the_worker(
    committed_sessionmaker: Factory, client: TestClient, redis_client: Redis
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)
    resp = _upload(
        client, project_id, source_id, b'[{"postId": "1"},', name="x.json", format="json"
    )
    assert resp.status_code == 202  # the file is parsed by the worker, not the API
    _work(redis_client)
    job = _row(sm, ProcessingJob, resp.json()["job"]["id"])
    assert (job.status, job.error_code) == (JobStatus.FAILED, "INVALID_JSON")
    assert _row(sm, ImportBatch, resp.json()["id"]).completed_at is None


def test_a_json_array_upload_imports(
    committed_sessionmaker: Factory, client: TestClient, redis_client: Redis
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)
    with open_fixture(SMALL_JSON) as stream:
        content = stream.read()
    body = _upload(client, project_id, source_id, content, name="x.json", format="json").json()
    assert body["format"] == "json"
    _work(redis_client)
    assert _row(sm, ImportBatch, body["id"]).records_accepted == 6


def test_an_explicit_language_tag_is_used(
    committed_sessionmaker: Factory, client: TestClient
) -> None:
    project_id, source_id = _project(committed_sessionmaker)
    body = _upload(client, project_id, source_id, b"", language_tag="bn-BD").json()
    assert body["language_tag"] == "bn-BD"


def _error(resp: Any, status: int, code: str, field: str | None) -> dict[str, Any]:
    assert resp.status_code == status, resp.text
    error: dict[str, Any] = resp.json()["error"]
    assert error["code"] == code
    assert error["request_id"] == resp.headers["x-request-id"]
    if field is not None:
        assert [d["field"] for d in error["details"]] == [field]
    return error


def test_unknown_project_is_404(
    committed_sessionmaker: Factory, client: TestClient, tmp_path: Path
) -> None:
    resp = _upload(client, uuid.uuid4(), uuid.uuid4(), b"{}\n")
    _error(resp, 404, "NOT_FOUND", "project")
    _nothing_written(committed_sessionmaker, tmp_path)


def test_another_projects_data_source_looks_like_an_unknown_one(
    committed_sessionmaker: Factory, client: TestClient, tmp_path: Path
) -> None:
    sm = committed_sessionmaker
    project_id, _ = _project(sm)
    _, foreign_source = _project(sm)
    foreign = _error(
        _upload(client, project_id, foreign_source, b"{}\n"), 404, "NOT_FOUND", "data_source"
    )
    unknown = _error(
        _upload(client, project_id, uuid.uuid4(), b"{}\n"), 404, "NOT_FOUND", "data_source"
    )
    foreign.pop("request_id"), unknown.pop("request_id")
    assert foreign == unknown
    _nothing_written(sm, tmp_path)


def test_archived_project_is_409(
    committed_sessionmaker: Factory, client: TestClient, tmp_path: Path
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)
    with sm.begin() as session:
        project = session.get(Project, project_id)
        assert project is not None
        project.status = ProjectStatus.ARCHIVED
    _error(_upload(client, project_id, source_id, b"{}\n"), 409, "CONFLICT", "project")
    _nothing_written(sm, tmp_path)


def test_unknown_adapter_is_409(
    committed_sessionmaker: Factory, client: TestClient, tmp_path: Path
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm, adapter="apify.removed_adapter")
    _error(_upload(client, project_id, source_id, b"{}\n"), 409, "CONFLICT", "adapter")
    _nothing_written(sm, tmp_path)


@pytest.mark.parametrize("tag", ["বাংলা-marker", "bn-১", "bn\n"])
def test_bad_language_tag_is_422_without_echo(
    committed_sessionmaker: Factory, client: TestClient, tmp_path: Path, tag: str
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)
    resp = _upload(client, project_id, source_id, b"{}\n", language_tag=tag)
    _error(resp, 422, "VALIDATION_ERROR", "language_tag")
    assert "marker" not in resp.text and "১" not in resp.text and "বাংলা" not in resp.text
    _nothing_written(sm, tmp_path)


def test_a_file_over_the_limit_is_413_and_nothing_is_written(
    committed_sessionmaker: Factory, make_client: Client, tmp_path: Path
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)
    small_limit = make_client(max_upload_bytes=100)  # header check allows 100 B + 1 MiB
    resp = _upload(small_limit, project_id, source_id, b"x" * 101)
    _error(resp, 413, "PAYLOAD_TOO_LARGE", "file")
    _nothing_written(sm, tmp_path)
    assert _upload(small_limit, project_id, source_id, b"x" * 100).status_code == 202


def test_a_broken_multipart_body_is_400(
    committed_sessionmaker: Factory, client: TestClient, tmp_path: Path
) -> None:
    project_id, _ = _project(committed_sessionmaker)
    resp = client.post(
        f"/api/v1/projects/{project_id}/imports",
        content=b"--abc\r\nnot a part header at all",
        headers={"content-type": "multipart/form-data; boundary=abc"},
    )
    _error(resp, 400, "BAD_REQUEST", None)
    assert "not a part" not in resp.text
    _nothing_written(committed_sessionmaker, tmp_path)


def test_storage_not_configured_is_503(
    committed_sessionmaker: Factory,
    client: TestClient,
    storage: LocalStorage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise StorageNotConfiguredError()

    monkeypatch.setattr(storage, "put", refuse)
    _error(_upload(client, project_id, source_id, b"{}\n"), 503, "SERVICE_UNAVAILABLE", None)
    _nothing_written(sm, tmp_path)


def test_a_storage_failure_is_a_generic_500(
    committed_sessionmaker: Factory,
    client: TestClient,
    storage: LocalStorage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise StorageError(f"disk said {tmp_path}")

    monkeypatch.setattr(storage, "put", broken)
    resp = _upload(client, project_id, source_id, b"{}\n")
    _error(resp, 500, "INTERNAL_ERROR", None)
    assert str(tmp_path) not in resp.text
    _nothing_written(sm, tmp_path)


def test_a_database_failure_after_storing_writes_no_batch(
    committed_sessionmaker: Factory,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("SELECT secret", {}, Exception("server gone"))

    monkeypatch.setattr(import_batches, "same_file_ids", fail)
    resp = _upload(client, project_id, source_id, b"{}\n")
    _error(resp, 500, "INTERNAL_ERROR", None)
    assert "secret" not in resp.text and "imports/" not in resp.text
    assert _count(sm, ImportBatch) == 0 and _count(sm, ProcessingJob) == 0
    assert len(_files(tmp_path)) == 1  # the orphan object: never referenced (plan, accepted)


def test_redis_down_still_returns_202_with_a_queued_job(
    committed_sessionmaker: Factory, make_client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    sm = committed_sessionmaker
    project_id, source_id = _project(sm)
    down = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2, socket_timeout=0.2)
    with caplog.at_level(logging.WARNING):
        resp = _upload(make_client(redis=down), project_id, source_id, b"{}\n", name="ভাষা.jsonl")
    assert resp.status_code == 202
    job = _row(sm, ProcessingJob, resp.json()["job"]["id"])
    assert (job.status, job.enqueued_at) == (JobStatus.QUEUED, None)

    (record,) = [r for r in caplog.records if r.getMessage() == "import enqueue failed"]
    entry = json.loads(JsonFormatter("api").format(record))
    assert entry["processing_job_id"] == str(job.id) and entry["exc_type"]
    batch = _row(sm, ImportBatch, resp.json()["id"])
    line = json.dumps(entry, ensure_ascii=False)
    assert "ভাষা" not in line and batch.file_storage_key not in line
