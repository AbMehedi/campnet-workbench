# M2-05a1 — `processing_jobs` table + job state service
Roadmap: M2-05a1 · Status: done (approved by the maintainer, 2026-12-10) · Date: 2026-12-10

Branch `feat/M2-05a1-processing-jobs`, from `main` (`a3f62e2`). Source: `M2-implementation.md`
Step 8, which the maintainer split on 2026-12-10 (too big for one slice): **a1** is the table and
its state machine, **a2** the import job function, worker sweeps, logging and end-to-end tests.
ADR 0006 §7 (jobs, D6: "`queued → running` exactly once per attempt"). Design §3.3, §14.3
(idempotent jobs, guarded transitions, heartbeats, sanitized error codes).

## Goal
Backend code can create a processing job for an import batch and move it through its life
(`queued → running → succeeded | failed`, back to `queued` for a retry) with transitions that
can't race: two deliveries of the same job, a sweep and a slow worker never both win, and a
worker whose attempt was taken over can no longer change the job. A sweep finds jobs whose
worker was lost and jobs that were never started.

## Scope
- In: `app/models/job.py` (+ import in `app/models/__init__.py`, so autogenerate, the drift test
  and the `committed_sessionmaker` truncation see it), one migration, `app/repositories/jobs.py`
  (the conditional UPDATEs), `app/services/jobs.py` (create, transitions, stale recovery),
  tests.
- Out (M2-05a2): enqueueing through RQ (`enqueue_job`) and the job function
  (`run_processing_job`, `import_job.run`); the startup and periodic sweeps in the worker
  (maintainer, 2026-12-10: startup **and** periodic, by overriding RQ 3.0's
  `Worker.run_maintenance_tasks`; a2 confirms it fires on a long-running worker); the logging
  allowlist; end-to-end tests with a worker.
- Out (later): lazy stale check on read (M2-05b); other job types (M2-08's media download must
  rewrite both the `job_type` and the `import_target` CHECKs); per-attempt history.

## Decisions
1. **One job per import batch** (`import_batch_id` unique, as Step 8). A failed import is
   retried by uploading again (a new batch). `create_import_job` refuses a batch that is already
   finalized.
2. **Not append-only.** `processing_jobs` is operational state: status, attempts, last error
   code. The research record stays in `import_batches` / `raw_records`. No per-attempt history
   in M2 (M2-08 has its own `media_download_attempts`).
3. **The database is the clock, at statement time.** Transition times (`enqueued_at`,
   `started_at`, `heartbeat_at`, `finished_at`) are written with SQL `clock_timestamp()`, and
   stale thresholds are compared with `clock_timestamp()`, never the app's clock. Not `now()`:
   in PostgreSQL that is the *transaction* start, so a heartbeat written at the end of a long
   chunk transaction would look older than it is. `created_at`/`updated_at` keep the model's
   existing `now()` defaults.
4. **Every transition is one conditional `UPDATE … RETURNING`**, no read-modify-write.
   **The attempt number is a fencing token:** `start` returns the job, and its `attempts` is the
   worker's token; every later transition of that worker (`heartbeat`, `set_progress_total`,
   `succeed`, `fail`, `requeue_or_fail`) takes `attempt` and matches
   `status = 'running' AND attempts = :attempt`. A slow worker whose job was requeued and
   restarted (attempt 2) can't touch it any more. A transition that matches nothing changes
   nothing and returns `None`/`False`. Terminal states (`succeeded`, `failed`) are never left.
5. **Error codes only.** `error_code` holds a stable upper-case code
   (`^[A-Z][A-Z0-9_]{0,63}$`, also a CHECK), never exception text (rule 6).
6. **Thresholds (Step 8):** a `running` job is lost after **5 min** without a heartbeat; a
   `queued` job not started **10 min** after it was (re)queued or last claimed for enqueue is
   claimed again; `max_attempts` defaults to **3**.

## Design
### Model `ProcessingJob` (`processing_jobs`)
| column | type | notes |
|---|---|---|
| id | uuid PK (`uuid_pk()`) | |
| project_id | uuid NOT NULL FK projects RESTRICT | |
| job_type | varchar(32) NOT NULL | CHECK `one_of(JobType)`: `import` |
| import_batch_id | uuid NULL | `uq_processing_jobs_import_batch_id`; composite FK `(import_batch_id, project_id)` → `import_batches(id, project_id)` RESTRICT |
| status | varchar(16) NOT NULL default `queued` | CHECK `one_of(JobStatus)` |
| attempts | integer NOT NULL default 0 | |
| max_attempts | integer NOT NULL default 3 | |
| progress_done | integer NOT NULL default 0 | |
| progress_total | integer NULL | |
| error_code | varchar(64) COLLATE "C" NULL | |
| requested_by_user_id | uuid NULL FK users RESTRICT | NULL until M4 |
| request_id | varchar(128) COLLATE "C" NULL | correlation |
| enqueued_at, started_at, heartbeat_at, finished_at | timestamptz NULL | `clock_timestamp()` only |
| created_at, updated_at | timestamptz | `updated_at` via the model's `onupdate` |

`enqueued_at` means "last (re)queued or claimed for enqueue"; NULL until the first claim, when
the sweep falls back to `created_at`.

CHECKs (literal values in the migration):
- `import_target`: `(job_type = 'import') = (import_batch_id IS NOT NULL)`;
- `attempts`: `max_attempts > 0 AND attempts >= 0 AND attempts <= max_attempts`;
- `queued_can_start`: `status <> 'queued' OR attempts < max_attempts` (a queued job can always
  be started, so no sweep returns it forever);
- `started_attempt`: `status = 'queued' OR attempts >= 1`;
- `progress`: `progress_done >= 0 AND (progress_total IS NULL OR progress_total >= 0)` (no
  `done <= total`: a2's per-chunk counter isn't proven bounded by the pre-pass);
- `error_code`: `error_code IS NULL OR error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'`;
- `failed_has_code`: `status <> 'failed' OR error_code IS NOT NULL`;
- `succeeded_no_code`: `status <> 'succeeded' OR error_code IS NULL`;
- `running_fields`: `status <> 'running' OR (started_at IS NOT NULL AND heartbeat_at IS NOT NULL)`;
- `finished`: `(status IN ('succeeded','failed')) = (finished_at IS NOT NULL)`.

Indexes: `ix_processing_jobs_project_newest (project_id, id)`; partial
`ix_processing_jobs_running (heartbeat_at) WHERE status = 'running'` (the lost-worker sweep).
Queued jobs are few; no index for them yet.

### Repository `repositories/jobs.py` (SQL only)
- Transitions that return the job use ORM `update(ProcessingJob)…returning(ProcessingJob)` with
  `execution_options(populate_existing=True)`, so a loaded instance is refreshed. After a
  no-match (`None`/`False`) a loaded instance is **not** refreshed: callers must not trust it
  (said in the service docstring).
- `heartbeat` and `set_progress_total` run on every chunk: `returning(ProcessingJob.id)` with
  `synchronize_session=False`, return `bool`; no entity refresh.
- `start(session, job_id)`: `queued → running` (`attempts < max_attempts` holds by CHECK);
  `attempts + 1`, `started_at = heartbeat_at = clock_timestamp()`, `progress_done = 0`,
  `error_code = NULL`.
- `heartbeat(session, job_id, attempt, progress_done)`;
  `set_progress_total(session, job_id, attempt, total)`.
- `succeed(session, job_id, attempt)`: `→ succeeded`, `finished_at`, `error_code = NULL`.
- `fail(session, job_id, attempt, code)`: `→ failed`, `finished_at`, `code`.
- `requeue_or_fail(session, job_id, attempt, code)`: one UPDATE with `CASE`: while
  `attempts < max_attempts` → `queued`, `enqueued_at = clock_timestamp()`, `finished_at` stays
  NULL; else → `failed`, `finished_at = clock_timestamp()`; both keep `code`.
- `requeue_lost(session, stale_after)`: the same `CASE` for every `running` job with
  `heartbeat_at < clock_timestamp() - stale_after`, code `WORKER_LOST`, no token (it keys on the
  stale heartbeat); `RETURNING`.
- `claim_unstarted(session, stale_after)`: `UPDATE … SET enqueued_at = clock_timestamp() WHERE
  status = 'queued' AND coalesce(enqueued_at, created_at) < clock_timestamp() - stale_after
  RETURNING`: a claim, so two sweepers never both return the same job.

### Service `services/jobs.py`
- `JobType`, `JobStatus` (StrEnums, in the model module), `JobErrorCode` (`WORKER_LOST`,
  `TRANSIENT_ERROR`, `INTERNAL_ERROR`, `FILE_MISSING`; a2 also passes `FileErrorCode` values).
  `fail`/`requeue_or_fail` refuse a code that doesn't match the pattern (`ValueError`) before
  the database CHECK.
- `create_import_job(session, batch, *, request_id=None) -> ProcessingJob` (no commit): refuses
  a finalized batch (`conflict`); `queued`, the batch's `project_id`; a second job for the batch
  → `conflict("processing job")` via `add_if_unique(…, "uq_processing_jobs_import_batch_id")`.
- `start_job`, `heartbeat`, `set_progress_total`, `succeed`, `fail`, `requeue_or_fail`: thin
  wrappers with the rules above.
- `recover_stale_jobs(session) -> list[ProcessingJob]`: `requeue_lost` (5 min), then
  `claim_unstarted` (10 min); returns the requeued and the claimed `queued` jobs, de-duplicated
  by id. The caller commits, then enqueues (a2). If an enqueue fails, the next claim comes after
  another 10 min.
- Docstring: not yet authorized (pre-M4), like the other M2 services, and sweeps are
  cross-project by design.
- **Note for a2:** when `heartbeat` returns False inside a chunk transaction, the worker has lost
  the job: the `on_chunk` hook must **raise** so the chunk rolls back, not return a flag.

## Tests
- **Unit:** error-code validation (accepts `WORKER_LOST`, `FileErrorCode` values; refuses lower
  case, spaces, 65 chars, Bangla); enum values match the CHECK literals.
- **Integration** (`db_session`; `committed_sessionmaker` for clocks and races). Every "row
  afterwards" assertion re-reads with `populate_existing`, so it can't pass on a stale instance.
  - create: defaults (`queued`, attempts 0, max 3); a second job for the batch → `CONFLICT`,
    asserting the constraint name, nothing written; a finalized batch → `CONFLICT`.
  - **transition table:** each of `start`, `heartbeat`, `succeed`, `fail`, `requeue_or_fail`
    from each of `queued`, `running`, `succeeded`, `failed`: the result and the row afterwards.
  - `start` on a preloaded instance: the same object shows `running`, `attempts == 1`,
    `heartbeat_at` set, `progress_done == 0`.
  - **fencing:** A starts, the sweep requeues A's job, B starts (attempt 2); then A's
    `heartbeat`, `set_progress_total`, `succeed`, `fail` and `requeue_or_fail` all return
    False/`None` and change nothing.
  - **races (threads, `committed_sessionmaker`):** session A runs `start` and keeps its
    transaction open; B's `start` in a thread blocks on the row lock; after A commits, B returns
    `None` and `attempts == 1`. Same shape for a sweep against an uncommitted fresh heartbeat:
    after the commit the sweep skips the job.
  - `requeue_or_fail` with attempts left → `queued`, code kept, `enqueued_at` set, `finished_at`
    NULL; last attempt → `failed`, `finished_at` set.
  - **clock:** two heartbeats in separate committed transactions give increasing
    `heartbeat_at`; `updated_at` changes on a transition.
  - `recover_stale_jobs`: a running job 6 min stale → `queued` + `WORKER_LOST` and returned; one
    4 min stale untouched; attempts exhausted → `failed` + `WORKER_LOST`, not returned; a queued
    job claimed 11 min ago returned (and its `enqueued_at` moves), 9 min ago not; never claimed
    and created 11 min ago returned; a second sweep right after returns none of them; terminal
    jobs untouched. (Times shifted with SQL `clock_timestamp() - interval`.)
  - constraints, asserting SQLSTATE and constraint name: `import_target`, `error_code`,
    `finished`, `running_fields`, `attempts`, `queued_can_start`, `started_attempt`,
    `failed_has_code`, `succeeded_no_code`; the composite FK refuses a batch of another project
    (`23503`).
  - the existing migration drift test covers model ↔ migration.
- Design §10.2: none of the 11 research checks apply directly (no research data changes); the
  import idempotency checks come with a2.

## Risks / open questions
- **Abandoned batch (decided by the maintainer, 2026-12-10: accepted end state):** a job that
  ends `failed` leaves its batch unfinalized with the raw records and posts of its committed
  chunks. A retry is a new upload, whose records then come out as `duplicate` of those posts.
  M2-05b shows such a batch as failed from its job's status.
- Size: about 400 lines of code plus tests; the transition table is parametrized to keep the
  tests short.

## Outcome (2026-12-10)
- Built as planned: `models/job.py`, migration `a5e1c0f3b7d2` (hand-written, checked by the
  drift test), `repositories/jobs.py`, `services/jobs.py`, `tests/unit/test_jobs_service.py`,
  `tests/integration/test_processing_jobs.py`. `services/errors.conflict` gained an optional
  fixed `reason` (used for "already finalized").
- Changed after the advisor's diff review:
  - **Sweeps lock in id order with `SKIP LOCKED`** (`requeue_lost`, `claim_unstarted`): two
    overlapping sweeps can't deadlock or return the same job, and a job whose worker is writing a
    heartbeat right now is skipped instead of waited for. The planned "sweep blocks on an
    uncommitted heartbeat" test became "sweep skips it"; a two-sweeps test was added.
  - Partial index `ix_processing_jobs_queued` on `coalesce(enqueued_at, created_at)
    WHERE status = 'queued'` for the unstarted-job sweep.
  - The service's error-code regex is compiled from the model's `ERROR_CODE_PATTERN`.
  - The clock test now proves `clock_timestamp()` within one transaction
    (`now() < first heartbeat < second heartbeat`); the no-op checks also compare `updated_at`.
- Not done: asserting the unique constraint's name in the second-job conflict test
  (`add_if_unique` doesn't expose it; it is the only unique constraint that can fire there).
- Checks: ruff, strict mypy, 509 unit tests locally; full suite 870 passed, 1 skipped
  (existing) in the `backend-test` container.
