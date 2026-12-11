# M2-05b1a — Import upload API (dev/test only)
Roadmap: M2-05b1a · Status: done (approved by the maintainer 2026-12-10; Docker check passed 2026-12-11) · Date: 2026-12-10

Branch `feat/M2-05b1a-import-upload`, from `main` (`0797395`). Source: `M2-implementation.md`
Step 9, split by the maintainer on 2026-12-10: **b1a** the upload (this plan), **b1b**
`GET /imports/{id}` and `GET /jobs/{id}`, **b2** the imports list and the per-record report.
The GET sections below are kept as the agreed design for b1b. ADR 0006 §6 (pre-auth import API, D1),
design §4.1, §6.1–6.5. Advisor review 2026-12-10: revise (applied below; open points at the end).

## Goal
A developer opens `/api/docs`, uploads a JSON or JSONL export for a project's data source, gets
202 with the batch and its queued job, and follows the import to `succeeded` (with counts) or
`failed` (with a code and how many records were stored first). Uploading the same file again
shows the earlier batch and imports every record as a duplicate.

## Scope
- In: `POST /api/v1/projects/{project_id}/imports`; dev/test-only mounting with a startup
  warning; the `get_current_actor` placeholder; the upload-limit middleware; new error codes; no
  echoed values in UUID validation errors; the upload service and its enqueue step; the
  `ImportOut`/`JobOut` schemas (the POST response); `python-multipart`; tests; a Docker check.
- Out (M2-05b1b): `GET /api/v1/imports/{import_id}` and `GET /api/v1/jobs/{job_id}` (designed
  below). Until then the tests read the database directly.
- Out (M2-05b2): `GET /projects/{id}/imports` (list, keyset pagination) and
  `GET /imports/{id}/records` (per-record report).
- Out (later): authentication and project-scoped authorization (M4-01/02): before M4, GET import
  and GET job are not project-scoped; only the data-source lookup on upload is. The demo dataset
  (M2-04f). Cleanup of orphan storage objects.

## Decisions (maintainer, 2026-12-10)
1. **Split** b1 / b2 as above.
2. **Reads stay read-only:** no lazy stale-job recovery in `GET /imports/{id}` and none after an
   upload (Step 9 had both). The worker sweeps about every 90 s (M2-05a2).
3. **Redis down at enqueue → still 202.** The job stays `queued` (committed), the failure is
   logged with `exc_type`, and the worker's sweep enqueues it after 10 min.
4. **A failed batch is shown, not hidden:** the import response carries the job's `status` and
   `error_code`, `completed: false`, and `records_stored` (raw records written before the
   failure). This is the accepted "abandoned" end state (M2-05a1).
5. **Docker check with the synthetic fixture files** through `/api/docs` (no demo dataset yet).
6. **Split by endpoint:** b1a (upload) and b1b (the two GETs), from the advisor's size estimate.
7. **415 for everything that isn't `multipart/form-data`**, urlencoded forms included.
8. **Filenames keep ZWJ/ZWNJ** (Bangla words use them); bidi and other controls are removed.

## Design

### Layering
- **Route** (`api/v1/imports.py`, sync `def`, threadpool): HTTP only. Parses the form, calls
  `processing.imports.submit_import(...)`, maps the result to `ImportOut`, sets `Location`.
- **`processing/imports.py` `submit_import(session_factory, storage, redis, ...)`**: the small
  orchestrator. It calls the service, then `enqueue_job` (which lives in `processing` because it
  names the job function, M2-05a2), swallowing and logging an enqueue failure (decision 3).
- **Service `services/import_uploads.py` `create_import(session_factory, storage, ...) ->
  CreatedImport(batch, job, same_file_batch_ids)`**: no Redis, no `processing` import. It **owns
  its transaction**, like `run_import`, and says so in its docstring: the storage write (up to
  50 MiB) must not hold a database transaction open, and the batch must only be committed after
  the file is stored.
- **Repositories:** `import_batches.same_file_ids(session, project_id, sha256, exclude_id,
  limit=5)` (newest first by `id`, UUIDv7; uses `ix_import_batches_project_file_sha256`);
  `raw_records.count_for_batch(session, batch_id)`; project, data source and job reads by id use
  `session.get`, as `services/imports.py` already does.

### Mounting, actor and middleware order (`main.py`, `api/deps.py`, `api/actor.py`)
- Only when `settings.app_env in RELAXED_ENVS`: include `imports.router` and `jobs.router`
  (prefix `/api/v1`), add the upload-limit middleware, and log one warning: "unauthenticated
  ingestion routes enabled (development/test only)". In production none of it exists (404).
- **Order:** `app.add_middleware` puts each new middleware outside the earlier ones, so
  `UploadLimitMiddleware` is added **before** `RequestContextMiddleware`. It then runs inside it:
  its responses carry `X-Request-ID`, `error.request_id`, CORS headers and an access-log line.
- `get_current_actor() -> Actor` returns `Actor(user_id=None, kind="dev-anonymous")` (frozen
  dataclass). Every new route depends on it, the single place M4-02 replaces.
  `uploaded_by_user_id` / `requested_by_user_id` stay NULL (ADR 0006).
- `get_storage_dep()` → `app.storage.get_storage()`.

### Upload limit (`core/upload_limit.py`, pure ASGI middleware)
FastAPI parses the multipart body before any dependency runs, so a dependency can't refuse a
large body in time. FastAPI's route-level `max_body_size` answers the Content-Length case with
Starlette's plain-text 413 (not the envelope), so we use our own middleware. It matches
`scope["path"]` against `^/api/v1/projects/[^/]+/imports$` with method `POST` only, and before
the body is read:
- `Content-Type` main type is not `multipart/form-data` (case-insensitive), or has no
  `boundary` parameter → 415 `UNSUPPORTED_MEDIA_TYPE` (urlencoded included: it can't carry a
  file; open point 2);
- no `Content-Length` (e.g. chunked), more than one, or not a non-negative integer → 411
  `LENGTH_REQUIRED`;
- `Content-Length > max_upload_bytes + 1 MiB` (multipart overhead) → 413 `PAYLOAD_TOO_LARGE`.
Responses use the standard envelope. The route also sets FastAPI's `max_body_size` to the same
header limit, as a second layer that counts real bytes. The exact file limit is
`storage.put(..., max_bytes=max_upload_bytes)` → 413.

### Errors (`core/errors.py`)
- Add `PAYLOAD_TOO_LARGE`, `LENGTH_REQUIRED`, `UNSUPPORTED_MEDIA_TYPE`, `SERVICE_UNAVAILABLE`
  with fixed messages; map 411, 413, 415, 503 in `_STATUS_CODES`.
- **No echo in validation details (rule 6):** pydantic's UUID message quotes the bad character
  ("found `S` at 0"). `validation_details` replaces the message of `uuid_parsing`/`uuid_type`
  errors with a fixed "must be a UUID"; an allowlist test pins that no detail contains the input
  for the error types our routes can raise (uuid, enum, string pattern, missing).
- Upload failures: `ObjectTooLargeError` → 413; `StorageNotConfiguredError` → 503; any other
  `StorageError` or database error → the generic 500 envelope, with only `exc_type` logged.

### `POST /api/v1/projects/{project_id}/imports` → 202
- **Form:** `file` (UploadFile, required), `data_source_id` (uuid), `format` (`json`|`jsonl`),
  `language_tag` (optional; default `project.default_language`; the `create_project` BCP 47
  regex, fullmatch), `duplicate_policy` (optional; only `skip_existing`). Bad values → 422
  `VALIDATION_ERROR` with field details, never the submitted value.
- **`create_import`**, in this order, so a refused request writes nothing:
  1. The project (missing → 404 `project`; archived → 409 `CONFLICT`); the data source **in this
     project** (missing or another project's → the same 404 `data_source` body); its adapter in
     the registry (else 409, field `adapter`, "not available").
  2. `storage.put(new_key("imports"), file, max_bytes=max_upload_bytes)` → key, size, SHA-256.
  3. One transaction: insert `import_batches` (adapter from the data source, latest registry
     version, `APP_VERSION`, sanitized filename, size, SHA-256, format, language, policy) and its
     job (`create_import_job`, with the request id); read `same_file_batch_ids` (excluding the
     new batch); commit. A failure here leaves an orphan storage object: harmless, never
     referenced (storage objects are never deleted, M2-06).
- **`submit_import`** then calls `enqueue_job`; on any exception it logs "import enqueue failed"
  with `exc_type` and still returns (decision 3).
- **The response's job** is the state at commit time; a fast worker may already have started it
  when the client reads it.
- **Filename:** basename only (split on `/` and `\`); remove characters of category `Cc`, `Cs`,
  `Co`, `Cn` and the bidi controls (U+202A–202E, U+2066–2069, U+200E/F, U+061C); keep ZWJ/ZWNJ
  and other `Cf` (Bangla words use them; open point 3); at most 255 code points; `None` or empty
  → `""`. Display only, never logged or used in a path.
- `APP_VERSION = "0.1.0"` in `app/core/version.py`, also used for FastAPI's `version` (the
  backend is not an installed package, so there is no metadata to read).

### `ImportOut` (POST response now; `GET /api/v1/imports/{import_id}` in b1b)
b1b: read-only (decision 2), unknown id → 404.
- batch: `id`, `project_id`, `data_source_id`, `format`, `adapter`, `adapter_version`,
  `language_tag`, `duplicate_policy`, `original_filename`, `file_sha256`, `file_byte_size`,
  `created_at`, `completed` (bool), `completed_at`;
- `counts`: `records_total`, `records_accepted`, `records_duplicate`, `records_rejected`,
  `issue_counts` — `null` until completed;
- `records_stored`: a count over `raw_records` by batch (the `(import_batch_id, record_index)`
  unique index; fine at 100 000 rows);
- `job`: `JobOut`;
- `same_file_batch_ids`: filled by the POST only, `[]` on GET.
Never the storage key, a path, a payload or post text.

### `JobOut` (in `ImportOut` now; `GET /api/v1/jobs/{job_id}` in b1b)
`id`, `job_type`, `import_batch_id`, `status`, `attempts`, `max_attempts`, `progress_done`,
`progress_total`, `error_code`, `enqueued_at`, `started_at`, `heartbeat_at`, `finished_at`,
`created_at`. Never RQ ids or internals. b1b: unknown id → 404.

### Files
`app/api/{actor,deps}.py`, `app/api/v1/imports.py`, `app/schemas/{__init__,imports,jobs}.py`,
`app/services/import_uploads.py`, `app/processing/imports.py`,
`app/repositories/{import_batches,raw_records}.py`, `app/core/{errors,upload_limit,version}.py`,
`app/main.py`, `pyproject.toml` + `uv.lock` (`python-multipart`).

## Tests
- **Unit:** filename sanitizing (paths, `..`, NUL and other controls, bidi controls removed;
  Bangla with ZWJ/ZWNJ kept; 255 cap; `None`/empty); the middleware on a tiny ASGI app (415
  wrong type, no boundary, urlencoded; 411 missing, duplicate, non-integer; 413; other paths
  and methods pass through); error codes and status mapping; validation details never contain
  the input (UUID with a marker and a Bangla digit `১`); `language_tag` (accepts `bn`, `bn-BD`;
  refuses `১`, a trailing newline).
- **Integration** (`ingestion_client`: the real `get_db`, `committed_sessionmaker`,
  `LocalStorage(tmp_path)` for **both** the app (`get_storage_dep`) and the worker
  (monkeypatched `app.processing.jobs.get_storage`), test Redis):
  1. Happy path: JSONL fixture → 202, `Location`, response job `queued` with `counts: null`
     and `records_stored == 0`; burst worker; the batch row → completed, counts as M2-04d; the
     job row `succeeded`; `uploaded_by_user_id` NULL.
  2. Re-import: same file → `same_file_batch_ids == [first]`; after the worker every record is
     `duplicate`, 0 new posts (the M2 exit criterion).
  3. Byte-exact: stored bytes equal the upload, SHA-256 equals `file_sha256` (§10.2 #1).
  4. Empty (0-byte) JSONL file → 202, then `succeeded` with zero counts.
  5. Malformed JSON upload → 202 (the file is only parsed by the worker); job row `failed`,
     `INVALID_JSON`, batch not completed. (How GET shows it: b1b.)
  6. Refusals through `create_app` — each asserts code, status, details field, `X-Request-ID` and
     `error.request_id`, no echoed value, and nothing written (no storage object, batch or job):
     411; 415 (JSON body, urlencoded); 413 by header; 413 by the real size under the header
     limit (`max_upload_bytes` lowered); missing `file` part 422; unknown project 404; other
     project's data source 404 with a body identical to a nonexistent one; archived project 409;
     unknown adapter 409; bad `format` / `language_tag` / `duplicate_policy` 422; malformed
     UUIDs in path and form 422 without echo; multipart without a valid body 400.
  7. Storage failure on `put` → 503 / 500 envelope; a database failure after `put` → 500, no
     batch row, no key or path in the body.
  8. Redis down at enqueue (client on an unused port) → 202, job `queued`, `enqueued_at` NULL.
  9. Production app (`secure_settings()`): the upload route 404; no warning; no middleware.
  10. Response safety: no storage key, `tmp_path` or synthetic post text in any response body.
- **Design §10.2:** #1 raw preserved byte-exact (test 3), duplicate policy (test 2), no real
  data in CI.

## Docker check (maintainer-run; synthetic fixtures only, ADR 0007)
1. `alembic current` equals `alembic heads`; `docker compose up --build -d` (new dependency).
2. Create a project and a data source with the dev CLI (`python -m app.cli`).
3. Upload `facebook_posts_small.jsonl` through `/api/docs`; the 202 response shows the batch
   and its queued job; the worker log has "import finished" (GETs come in b1b).
4. Upload it again: every record `duplicate`, `same_file_batch_ids` holds the first batch.
5. One `curl` upload above the limit: 413 envelope, and the connection behaves (TestClient
   can't show an unread-body 413 on a real server).

**Result (maintainer, 2026-12-11): all steps passed.** `alembic current` matched `heads`; the
first upload returned 202 with a `queued` job and the worker logged "import finished" with 6 of
6 accepted; the re-upload listed the first batch in `same_file_batch_ids` and imported 6
duplicates; a 60 MB upload returned 413 `PAYLOAD_TOO_LARGE`.

**Commands (fish, repo root; reuse them to debug the upload path):**
```fish
docker compose up --build -d
docker compose exec backend alembic current     # must equal the next line
docker compose exec backend alembic heads
set PROJECT (docker compose exec -T backend python -m app.cli create-project --slug upload-check --name "Upload check" --language bn)
set SOURCE (docker compose exec -T backend python -m app.cli create-data-source --project upload-check --name "Upload check posts" --adapter apify.facebook_posts)
echo $PROJECT $SOURCE                           # both IDs, or the `set` was skipped
curl -s -i -X POST http://127.0.0.1:8000/api/v1/projects/$PROJECT/imports \
  -F file=@backend/tests/fixtures/apify/facebook_posts_small.jsonl \
  -F data_source_id=$SOURCE -F format=jsonl     # -i shows the status line and headers
docker compose logs --since 5m worker | grep "import finished"
docker compose logs --since 5m worker | grep -i "fail"   # import/enqueue failures (ids, codes)
docker compose logs --since 5m backend          # access log with request ids
head -c 60000000 /dev/zero > /tmp/big.bin       # over the limit → 413
```
- A slug is used once: if `create-project` refuses, the project exists; pass its printed ID to
  `set PROJECT <id>` or pick a new slug.
- fish variables live only in that terminal; re-`set` them in a new window.
- The error envelope's `request_id` matches the `X-Request-ID` header and the backend log line.

## Risks / open points
1. **Size:** split by endpoint (decision 6); b1a is still about 450 lines of code plus tests.
2. **Body spooling:** python-multipart spools the file part to a temporary file before the route
   runs (two writes per upload, up to ~51 MiB); 404/409 checks therefore run after the body is
   received. Fine for dev/test.
3. **`same_file_batch_ids` on GET:** POST only for now; easy to add later.

## Implementation notes (2026-12-10)
- **No route-level `max_body_size`:** the limit would have to be fixed when the router module is
  imported, but `max_upload_bytes` is a setting read in `create_app`. The middleware's header
  check plus `storage.put(max_bytes=…)` enforce the limit; a body longer than its
  `Content-Length` is not read by the server.
- `records_stored` in the POST response is 0 (a new batch has no records); the count query
  (`raw_records.count_for_batch`) comes with the GETs in b1b, where it is first needed.
- `check_language_tag` moved into `services/projects.py` as a public function, shared by
  `create_project` and the upload.
- Storage errors map in the service: `ObjectTooLargeError` → 413 (`too_large("file")`),
  `StorageNotConfiguredError` → 503 (`unavailable()`); others fall through to the generic 500.
- Tests: `tests/unit/test_upload_api.py` (sanitizer, header checks, envelopes with request id
  through `create_app`, no echo, production 404); `tests/integration/test_imports_api.py`
  (upload to worker, byte-exact storage, re-import duplicates, empty and malformed files,
  refusals with nothing written, storage and database failures, Redis down).
- Diff review (advisor, 2026-12-10, approve with changes), applied: any `Transfer-Encoding`
  header → 411 (a chunked body with a small `Content-Length` would otherwise be framed by its
  chunks, with no size limit before spooling); the filename also drops line/paragraph
  separators (`Zl`, `Zp`) and the invisible tag characters (U+E0000–E007F); `.`/`..` pinned as
  display text; tests for a JSON-array upload and for the "import enqueue failed" log (ids and
  `exc_type` only).
- Not done (decided): no byte-counting `receive` wrapper. With `Transfer-Encoding` refused,
  the server reads at most `Content-Length` bytes, and the route is dev/test only. The project
  and data source are checked in a separate session from the insert, so a project archived in
  between still gets its batch: harmless before M4, re-check then. The `Location` header names
  `GET /imports/{id}`, which arrives with b1b (next). "import enqueue failed" is also logged
  when the enqueue worked but recording `enqueued_at` failed: harmless (the sweep and
  `start_job` are idempotent).
