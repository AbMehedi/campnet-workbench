# M2-05a2 — Import job function + worker sweeps
Roadmap: M2-05a2 · Status: done (approved by the maintainer 2026-12-10, with D5 and D6; Docker check passed 2026-12-10) · Date: 2026-12-10

Branch `feat/M2-05a2-import-job`, from `main` (`6a1fe09`). Source: `M2-implementation.md` Step 8,
second half of the split (a1: [plan](M2-05a1-processing-jobs.md)). Where Step 8's SQL or
signatures differ from a1, a1 wins (attempt fencing, `clock_timestamp()`, claim-based sweeps).
ADR 0006 §7, design §3.3, §14.3. Advisor review 2026-12-10: approve with changes (applied below).

## Goal
A committed import batch with a `queued` processing job is imported by the `default` worker: the
file is read from storage, checked and imported in chunks, the job reports progress and ends
`succeeded` or `failed` with a stable code. Lost and never-started jobs are found by a sweep that
runs at worker startup and then periodically.

## Scope
- In: `enqueue_job`; `run_processing_job` + `import_job.run`; a cached `get_storage()`; the
  startup and periodic sweeps in the worker; the logging allowlist; an `on_finalize` hook on
  `run_import`; end-to-end tests with a burst worker; a manual Docker check.
- Out: the HTTP API that creates batches and jobs (M2-05b); lazy stale check on read (M2-05b);
  other job types (M2-08); per-attempt history; retry backoff.

## Decisions (maintainer, 2026-12-10)
1. **Periodic sweep, `maintenance_interval=60`** on the `default` worker. RQ checks it before
   each dequeue and after each idle dequeue timeout (45 s with `WORKER_TTL_S = 60`), so on an
   idle worker the checks fall at 0, 45, 90 s…: in practice a sweep about every **90 s**. RQ's
   own registry cleanup runs at the same cadence; it takes a Redis lock per queue and is cheap.
2. **Storage:** `app/storage/__init__.py` gets `get_storage()` with `lru_cache` over
   `build_storage(get_settings())`. Tests call `get_storage.cache_clear()` and monkeypatch.
3. **Transient error → requeue and enqueue at once** (best effort). No backoff: a short outage
   can use up the 3 attempts within seconds (accepted; backoff is out of scope).
4. **One slice.**

**Confirmed by the maintainer (2026-12-10), from the advisor review:**
- **D5. Timeout → `failed` with a new code `JOB_TIMEOUT`.** RQ raises `JobTimeoutException`
  (an `Exception`) inside the job; a timeout on the same file would repeat, so retrying wastes
  attempts. Alternative: leave the job `running` for the sweep to retry.
- **D6. Sanitized failure in Redis.** Re-raising the original exception would make RQ store its
  `exc_info` (traceback + `str(exc)`, which can hold SQL, server messages or JSON fragments) in
  Redis. Instead the job function raises `JobFailedError(code)` `from None` (message = the code
  only), so the RQ failed registry still shows a failure but stores no internals;
  `failure_ttl` lowered to 1 h. Development tracebacks stay in the worker log only (ADR 0003).

## Design

### Layering
`enqueue_job` must name the job function, so it lives in `processing/`, not in `services/`
(a service importing `processing` would be circular and against the layering). Built in
`processing/jobs.py` next to `run_processing_job`, not a separate `processing/enqueue.py`: the job
function re-enqueues after a transient error, so two modules would import each other.

### `processing/jobs.py` — `enqueue_job(session_factory, redis, job)`
- `queues.enqueue(Queue(DEFAULT_QUEUE, connection=redis), run_processing_job,
  args=(str(job.id),), meta={"request_id": job.request_id} if set, job_id=f"pj-{job.id}-{uuid4().hex[:8]}",
  timeout=IMPORT_JOB_TIMEOUT_S, result_ttl=0, failure_ttl=3600)` (keywords checked against RQ 3
  `enqueue_call`). Passing the job's stored `request_id` keeps the correlation when the sweep
  re-enqueues (the context variable is empty there). The random suffix keeps every delivery's RQ
  id unique; `start_job` makes extra deliveries harmless.
- Then one short transaction: new `repo.mark_enqueued(job_id)` = `UPDATE … SET enqueued_at =
  clock_timestamp() WHERE id = :id AND status = 'queued'`. Enqueue first, timestamp second: a
  crash between them only makes the sweep claim the job early, which is harmless.
- `IMPORT_JOB_TIMEOUT_S = 3600` (100 000 records, the parser's cap).

### `processing/jobs.py` — `run_processing_job(processing_job_id: str) -> None`
Wiring: `session_factory = get_sessionmaker()`, `storage = get_storage()`, and for a re-enqueue
`redis = rq.get_current_job().connection`. Tests get the same: `committed_sessionmaker` yields
`get_sessionmaker()`.
1. `get_engine().dispose(close=False)` first: the forked work horse must not reuse the parent's
   pooled connections (the sweep's). Per job, which is also per horse. In-process
   `SimpleWorker` tests run it too (orphans pooled connections, harmless); they don't exercise a
   fork, so only the Docker check covers forking.
2. `start_job` in its own transaction. `None` → log "job delivery ignored", return. If
   `start_job` itself raises (database down): there is no attempt token, so log `exc_type` and
   raise `JobFailedError(TRANSIENT_ERROR)`; the sweep claims the job after 10 min.
3. Dispatch on `job_type` (only `import`) with the job id and its `attempts` (fencing token).
4. `_handle_failure`, matched most-specific first:

| raised | job transition | then |
|---|---|---|
| `JobLostError` (any fencing check failed) | none: another attempt owns the job | return |
| `ImportFileError(code)` | `fail(code)` | return |
| `ObjectNotFoundError` | `fail(FILE_MISSING)` | return |
| `JobTimeoutException` (RQ) | `fail(JOB_TIMEOUT)` (D5) | return |
| `StorageNotConfiguredError`, `InvalidStorageKeyError` (permanent) | `fail(INTERNAL_ERROR)` | raise `JobFailedError` |
| other `StorageError`; `sqlalchemy.exc.OperationalError`, `InterfaceError`, `TimeoutError` (pool) | `requeue_or_fail(TRANSIENT_ERROR)`; if requeued, `enqueue_job` (best effort, its own errors logged by `exc_type`) | raise `JobFailedError` |
| anything else (incl. `ImportBatchStateError`, `ImportInvariantError`) | `fail(INTERNAL_ERROR)` | raise `JobFailedError` |

   - `JobFailedError(code)` is raised `from None` (D6); log lines carry `code` and `exc_type`
     only, never `str(exc)`, payloads, file names or storage keys.
   - A transition that returns `None` is logged as "job lost"; nothing more.
   - If the transition itself fails (database down): log `exc_type`, raise
     `JobFailedError(TRANSIENT_ERROR)`; the sweep recovers the job after 5 min.
   - `redis.exceptions.ConnectionError` is not in the table: Redis is used only by the
     best-effort re-enqueue, which catches its own errors.
   - `BaseException`s (`SystemExit`/SIGTERM on a cold shutdown, `KeyboardInterrupt`) are not
     caught: after `docker compose restart worker` a job stays `running` until the sweep finds
     it 5 min later. Intended.

### `processing/import_job.py` — `run(session_factory, storage, job_id, attempt)`
Every fenced transition that returns `False`/`None` raises `JobLostError`.
1. Load the batch (job → `import_batch_id`). Adapter lookup and check stay in `run_import`'s
   preflight (`ADAPTER_UNAVAILABLE`, `ADAPTER_MISMATCH`).
2. **Integrity:** stream `storage.open(batch.file_storage_key)` through SHA-256; mismatch with
   `file_sha256` → `ImportFileError(FILE_INTEGRITY_ERROR)`. A separate pass, so a corrupted file
   reports `FILE_INTEGRITY_ERROR`, not a parse error.
3. **Pre-pass:** `validate_json_array` / `count_jsonl_records` by `batch.import_format`, then
   `set_progress_total` (False → `JobLostError`). Nothing is inserted before this pass succeeds.
4. **Import:** reopen; `run_import(session_factory, batch_id, iter_records(stream, fmt),
   on_chunk=…, on_finalize=…)`.
   - `on_chunk(session, stored)`: `heartbeat(session, job_id, attempt, stored)`; False →
     `JobLostError`, so the chunk rolls back (a1 note).
   - `on_finalize(session)`: `heartbeat(…, progress_done=total)` then `succeed`; either failing
     → `JobLostError`. Setting `progress_done = progress_total` here covers an empty file and a
     resumed run whose records were all stored already (no chunk fires).
5. **`_HeartbeatReader`** wraps the stream in steps 2–3 (not step 4, which heartbeats per
   chunk) and heartbeats in its own short transaction at most every 30 s, passing
   `progress_done = 0`. Safe: `start` reset progress to 0 and no chunk has run yet in this
   attempt. False → `JobLostError`. Typing: the parsers take `BinaryIO` but only call `read`;
   loosen their parameter to a small `Readable` Protocol (as `storage.base.ReadableBinary`) so
   strict mypy passes without a cast.
6. Log "import finished" with `records_total/accepted/duplicate/rejected` (from the finalized
   batch), or "import failed" with `code`.

**Change to `run_import` (`services/imports.py`):** an optional `on_finalize(session)` hook,
called inside the finalize transaction after `finalize_batch`. Finalizing the batch and marking
the job `succeeded` commit together, so a batch is never finalized while its job is still
`running` (a retry could never finish it: preflight refuses a finalized batch). Existing callers
unchanged.

### `services/jobs.py`
`JobErrorCode` gains `JOB_TIMEOUT` (D5). No other change.

### `worker.py`
- `CampnetWorker.run_maintenance_tasks()` calls `super()`, then, if the worker serves
  `DEFAULT_QUEUE`, `sweep_stale_jobs(connection)`: `recover_stale_jobs` in one transaction,
  commit, then `enqueue_job` per returned job, **each in its own `try/except`**, so one failed
  enqueue doesn't skip the rest. The whole sweep is also wrapped; failures log `exc_type`
  ("stale-job sweep failed") and never stop the worker.
- RQ runs maintenance on the first loop iteration (`last_cleaned_at is None`), burst mode
  included, before the first dequeue: this **is** the startup sweep, no extra call in `main`.
- `build_worker` sets `maintenance_interval=SWEEP_INTERVAL_S` (60) for `default` only. The
  `health` worker keeps RQ's default and stays DB-free.
- Logs "stale jobs recovered" with `count` when the sweep returns any.

### `core/logging.py`
Extend `ALLOWED_EXTRA_FIELDS` with `processing_job_id`, `job_type`, `import_batch_id`,
`attempt`, `count`, `records_total`, `records_accepted`, `records_duplicate`,
`records_rejected`.

## Tests
- **Unit:**
  - `_handle_failure` table with fake transitions: each exception class (incl.
    `JobTimeoutException`, `StorageNotConfiguredError`, `InvalidStorageKeyError`, pool
    `TimeoutError`) → transition, return vs `JobFailedError`, and `JobFailedError` carries no
    cause and only the code; a transition that raises; `start_job` raising.
  - `_HeartbeatReader`: heartbeats at most once per interval (fake clock), bytes unchanged,
    False → `JobLostError`.
  - `enqueue_job`: id format, options, `meta` carries the stored `request_id`.
  - `build_worker`: interval set for `default` only. Allowlist has the new fields.
- **Integration** (`committed_sessionmaker`, `redis_client`, `LocalStorage(tmp_path)` via the
  `get_storage` override, `CorrelatedSimpleWorker` burst on `default`; synthetic Apify fixtures
  from M2-04d):
  1. Happy path, JSON and JSONL → `succeeded`, counts as in the M2-04d end-to-end test,
     `progress_done == progress_total`, batch finalized.
  2. Empty file → `succeeded`, `progress_total == progress_done == 0`.
  3. Duplicate delivery → one import, `attempts == 1`.
  4. Crash recovery: commit half the records (an `on_chunk` that raises after the first chunk),
     job `running` with a 6-min-old heartbeat, sweep → `queued` + `WORKER_LOST`; worker →
     `succeeded`, nothing duplicated, `attempts == 2`.
  5. Resumed-complete: all records stored, batch open, job requeued → `succeeded`,
     `progress_done == progress_total`.
  6. Attempts exhausted → `failed` + `WORKER_LOST`, not enqueued.
  7. Corrupted stored file → `failed` + `FILE_INTEGRITY_ERROR`, no raw records.
  8. Malformed JSON array → `failed` + `INVALID_JSON`, no raw records.
  9. Missing file → `failed` + `FILE_MISSING`.
  10. Transient error (storage `open` raises `StorageError` once) → requeued, re-enqueued, ends
      `succeeded`, `attempts == 2`. Non-transient `StorageNotConfiguredError` → `failed` +
      `INTERNAL_ERROR` after one attempt.
  11. Fencing: the job is taken over (attempt bumped from another session) before a chunk, and
      separately before `set_progress_total` → the old attempt changes nothing, its chunk rolls
      back.
  12. Atomic finalize: `succeed` forced to return `None` → batch stays unfinalized.
  13. Worker sweep: a `queued` job never enqueued (`enqueued_at` 11 min ago) is picked up by a
      burst worker's first maintenance run and ends `succeeded`; a `health` worker's
      maintenance does not sweep; one failing `enqueue_job` doesn't stop the others.
  14. Leaks, success and failure paths, `APP_ENV` `test` and `development`: captured log lines
      carry `job_id` and `processing_job_id`, and neither they nor the RQ failed job's stored
      `exc_info` contain the synthetic Bangla post text, the file name or the storage key.
- **`run_import` tests (existing file):** `on_finalize` runs in the finalize transaction; if it
  raises, the batch stays open.
- **Manual (Docker):** create a project and data source with the CLI, store a fixture file and
  create the batch and job from a Python shell in the backend container, enqueue; the `worker`
  logs "import finished" with the counts (this is the fork check). Then a `queued` job
  with an old `enqueued_at` is picked up by the periodic sweep within about 90 s.
- **Design §10.2:** idempotent re-run (no duplicate raw records after recovery, tests 4–5); raw
  data unchanged by a retry (append-only triggers).

## Risks / open questions
- D5 and D6 confirmed by the maintainer (2026-12-10).
- **A long import blocks sweeps on the same worker:** with one `default` worker, maintenance
  doesn't run while a job executes. Acceptable: the running job heartbeats itself, and queued
  jobs couldn't run earlier anyway.
- **Duplicate deliveries behind a long import:** `claim_unstarted` re-enqueues every `queued`
  job waiting more than 10 min, so behind a 1-hour import each waiting job collects about one
  extra RQ delivery per 10 min. Harmless (`start_job` guard) and bounded by the backlog; revisit
  if M2-08 queues many jobs.
- **Parser signature change** (`BinaryIO` → a `read`-only Protocol): type-only, no behavior
  change.
- Size: about 400 lines of code plus tests, at the slice limit.

## Implementation notes (2026-12-10)
- Tests as built: `tests/unit/test_processing_jobs.py` (failure table, `_handle_failure` with
  fake transitions, `start_job` failing, `HeartbeatReader`, `enqueue_job` options, allowlist);
  `tests/integration/test_import_job.py` (cases 1–14); `on_finalize` tests in
  `test_import_run.py`; the worker interval check in `test_worker_health.py` (building a worker
  needs Redis).
- Case 14, development: the formatter's `traceback` field may hold exception text (ADR 0003
  allows tracebacks in development logs); the test checks every other field in both modes, and
  that RQ's stored `exc_string` holds only `JobFailedError: INTERNAL_ERROR`.
- Logs show `"job failed"` with `status` and `code` for every failure that changed the job;
  `exc_info` is attached and printed only in development.
- Manual Docker check, run by the maintainer on 2026-12-10 (the local stack may hold real data,
  ADR 0007): a synthetic JSONL import through the forking `default` worker ended `succeeded`,
  attempts 1, progress 6 / 6, batch total 6 accepted 6. Two minutes later the worker log had no
  "stale-job sweep failed" line, so the parent's periodic sweep survived the forked job (fork
  safety). Found on the way: the local database was one migration behind (M2-05a1's
  `processing_jobs`); run `alembic current` against `alembic heads` before a Docker check.
- Diff review (advisor, 2026-12-10, approve with changes), applied: the "import finished" counts
  are read inside the finalize transaction, so a failing read can't touch a succeeded job;
  `ObjectTooLargeError` and `ObjectAlreadyExistsError` are permanent (`INTERNAL_ERROR`); the
  production `CampnetWorker` resolves `run_maintenance_tasks` to the sweep mixin (test); a
  sweep-enqueued delivery keeps the stored `request_id` (test). Roadmap box ticked only after
  the Docker check.
- Not done (noted): no end-to-end test of an RQ timeout (`JOB_TIMEOUT` is covered by the unit
  table only), of an unknown `job_type` (the CHECK forbids it) or of `start_job` failing at
  integration level. Resumed imports re-parse already-stored records without a heartbeat:
  seconds for 100 000 records, far below the 5-minute threshold; revisit if parsing gets
  heavier (M2-08). A failed job's batch stays open (the "abandoned" end state decided for
  M2-05a1); M2-05b must show it clearly.
