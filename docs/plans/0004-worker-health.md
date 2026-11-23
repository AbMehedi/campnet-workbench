# 0004 — Worker health check and job-aware worker logs
Roadmap: M1-05 · Status: done (pending maintainer review) · Date: 2026-11-24
Branch: `feat/M1-05-worker-health` (from `main`; independent of M1-04)

## Goal
Operators can tell whether the background worker can actually receive and run jobs
(`GET /api/v1/health/worker`). Every log line written while a job runs carries its `job_id`
and the `request_id` of the API request that enqueued it (design §14.1, §14.2).

## Scope
- In:
  - A no-op canary job on a dedicated high-priority `health` queue.
  - `GET /api/v1/health/worker`: passive, non-blocking, rate-limited canary enqueue.
  - `job_id` context variable stamped on log records; request→job correlation through an
    `enqueue()` helper that stores the request ID in job meta at creation time.
  - A `CampnetWorker` subclass that sets both IDs around each job; `worker_ttl = 60`.
  - A **separate `worker-health` process** (Compose service) that listens only on `health`;
    the main `worker` listens on `default`. `python -m app.worker --queue {default,health}`.
  - Unit and integration tests, including a real in-process RQ worker.
- Out (later slices):
  - `processing_jobs` table, retries, progress, curator-visible job status (§14.3, M2-05).
  - A Compose `healthcheck:` for the worker container.
  - Authentication on health endpoints (they reveal no details).

## Design

Agreed with the maintainer (Phase 0.5): a separate endpoint (worker down ≠ API not ready); a
passive canary (30 s enqueue rate limit, 2 min stale window); a response with no worker
names, hosts, queue sizes or job IDs; `job_id` via a context variable; correlation included;
`pending` for the first call after idle; canary on its own queue; `worker_ttl = 60`; a
**separate health worker now**.

**What each check proves (consequence of the separate health worker):**
- `checks.workers`: at least one *main* worker (queue `default`) is alive. Its RQ registry key
  exists; with `worker_ttl = 60` the key is refreshed every 45 s when idle and while a job runs,
  and expires about 2 min after the worker dies.
- `checks.jobs`: the canary, run by `worker-health`, proves the job system works end to end
  (Redis, image, code, enqueue → execute). It does **not** prove the main worker executes jobs.
  A hung main-worker job is bounded by its `job_timeout` (set per job type from M2).
- So a long job on `default` never makes the endpoint 503, and there's no `busy` state.

### How RQ 3.0 behaves (verified in `.venv`, shapes the design)
- An **idle** worker refreshes its registry key only when its blocking dequeue times out,
  every `worker_ttl - 15` s (405 s by default). The key expires `worker_ttl + 60` s after the
  last refresh. So `last_heartbeat` can't tell "idle" from "dead": we use key existence for
  liveness, and the canary for "can run jobs".
- `last_heartbeat` is written from the worker's own clock. We don't compare it with anything.
- `execute_job(job, queue)` runs in the parent process around the forked work horse (`Worker`)
  or inline (`SimpleWorker`). Context variables set there are inherited by the horse. So one
  override covers RQ's success/failure lines ("Job OK", `_finalize_success`) **and** the
  parent-side lines (horse killed, timeout, horse finished).

### Modules
- `app/processing/__init__.py`, plus:
- `app/processing/queues.py`:
  - `HEALTH_QUEUE = "health"`, `DEFAULT_QUEUE = "default"`.
  - `WORKER_QUEUE_CHOICES = (DEFAULT_QUEUE, HEALTH_QUEUE)`; each worker process serves exactly
    one queue.
  - `enqueue(queue, func, *, args=(), kwargs=None, meta=None, **job_options) -> Job`: merges
    `{"request_id": request_id_var.get()}` into `meta` **at creation** (`queue.enqueue_call(...,
    meta=...)`), so a worker can never dequeue the job before its meta exists. Job-function
    arguments (`args`/`kwargs`) are kept apart from RQ options (`job_timeout`, `ttl`, ...).
- `app/processing/health.py`:
  - `canary()` job: writes Redis `TIME` to `campnet:health:canary:last_ok` (EX 1 day), using
    `get_current_job().connection`.
  - `request_canary(redis)`:
    1. `SET campnet:health:canary:lock NX EX 30`; if that loses, return.
    2. `SET campnet:health:canary:pending_since <now> NX`. This keeps the **oldest** canary that
       hasn't been answered yet; it is cleared (by the endpoint) once `last_ok >=
       pending_since`.
    3. Enqueue `canary` on `health` (`ttl=120`, `timeout=10` — RQ 3's name for the job
       timeout in `enqueue_call`, `result_ttl=0`,
       `failure_ttl=600`).
    4. If step 3 raises, delete the lock so the next call retries immediately (no 30 s gap
       with nothing queued).
  - `evaluate_worker_health(now, last_ok, pending_since, workers) -> WorkerHealth`: a pure
    function; the table below.
  - `now`, `last_ok` and `pending_since` all come from Redis `TIME`, so container clock skew
    doesn't matter.
- `app/worker.py`:
  - `CorrelatedJobMixin.execute_job(job, queue)` sets `job_id_var` and `request_id_var` (meta
    value re-validated with the request-ID rules; invalid → `None`) and resets them in
    `finally`.
  - `CampnetWorker(CorrelatedJobMixin, Worker)`, `worker_ttl = 60`, `log_job_description=False`.
  - `main(argv)` parses `--queue` (choices above, default `default`).
  - Tests use `CorrelatedJobMixin` + `SimpleWorker`.
  - Remove the old `QUEUE_NAMES`.
- `app/core/logging.py`:
  - Add `job_id_var`; the record factory stamps `record.job_id`; `JsonFormatter` emits
    `"job_id"` (null outside jobs).
  - Move the request-ID validation regex here (shared by the middleware and the worker) so the
    worker doesn't import the ASGI middleware.
- `app/api/v1/health.py`: new `GET /health/worker`.
  - `Cache-Control: no-store` (a GET with a side effect).
  - Redis/RQ failures are caught and logged with `exc_type` only, like `/ready`.

### Health evaluation
Live main worker: listed in RQ's `rq:workers:default` set **and** its registry key still
exists (`SMEMBERS` + `EXISTS`, one round trip). We deliberately don't build `rq.Worker`
objects (`Worker.all`): their constructor raises the shared request client's socket timeout
from 2 s to the worker's dequeue timeout (found in diff review).
While a job runs, the forking worker refreshes its key every `job_monitoring_interval` (30 s)
with a 90 s TTL; when idle, every 45 s with a 120 s TTL.

Each call: read `last_ok`/`pending_since`; if `last_ok >= pending_since`, clear
`pending_since` with an atomic compare-and-delete (Lua: delete only if unchanged); call
`request_canary`; re-read `pending_since`; then evaluate. If `pending_since` is absent but the
enqueue lock is held, a concurrent call has just enqueued a canary → `pending`, so our own rate
limit never causes a 503.

| Condition (checked in order) | `checks.workers` | `checks.jobs` | `status` | HTTP |
|---|---|---|---|---|
| Redis/RQ unreachable | `unknown` | `unknown` | `degraded` | 503 |

`workers` and `jobs` are evaluated independently; `status` combines them:

| `checks.workers` | when |
|---|---|
| `ok` | ≥ 1 live main worker |
| `none` | no live main worker |

| `checks.jobs` | when |
|---|---|
| `ok` | `last_ok` ≤ 120 s ago |
| `pending` | an unanswered canary has been pending ≤ 120 s |
| `stale` | otherwise (pending > 120 s, e.g. `worker-health` down) |

`status`: `degraded` (503) if either check is `none`/`stale`/`unknown`; else `pending` (200) if
`jobs` is `pending`; else `ok` (200).

- After an idle period the **first call returns `pending` (200)**, and a call a few seconds later
  returns `ok`.
- `pending` is **bounded**: `pending_since` is set only once per unanswered canary, so
  however often a monitor polls, a worker that never runs the canary is reported `stale` (503)
  120 s after the first unanswered enqueue.
- Monitors should alert on 503 only.

Response shape (nothing else):
```json
{"status": "ok|pending|degraded",
 "checks": {"workers": "ok|none|unknown", "jobs": "ok|pending|stale|unknown"}}
```

### Logging
- The record factory stores the IDs under private attributes (`campnet_request_id`,
  `campnet_job_id`); the JSON keys stay `request_id`/`job_id`. Reason (found in diff review):
  RQ logs job failures with `extra={"job_id": ...}`, and logging raises `KeyError` when
  `extra` reuses an attribute the factory set, which broke RQ's failure handling. The formatter
  falls back to RQ's `job_id` extra.

## Tests
- Unit:
  - `main(argv)` parses `--queue`, rejects unknown queues, and builds `CampnetWorker` with
    `worker_ttl = 60`.
  - `evaluate_worker_health`:
    - every table row and both 120 s boundaries;
    - the first call after idle → `pending`;
    - **polling every 10 s with no canary completing → `stale` at 120 s after the first
      unanswered enqueue** (simulated over `request_canary` + evaluate with a fake clock);
    - `last_ok >= pending_since` clears pending.
  - The record factory stamps `job_id`; the formatter emits `job_id: null` outside jobs.
  - `enqueue()` puts `request_id` into the meta passed at creation, merges caller meta, and keeps
    job args separate from RQ options (fake queue).
  - Mixin: an invalid `meta["request_id"]` (newline, too long) is dropped; the context
    variables are reset after the job.
  - `request_canary` releases the lock when enqueue raises.
- Integration (`redis_client`, real Redis):
  - No worker registered → 503 `workers: none`.
  - The rate limit holds: two calls inside 30 s enqueue exactly one canary on `health`.
  - Full path:
    1. Register a live main worker: construct `CampnetWorker([default])` and call
       `register_birth()`; `register_death()` in a finalizer.
    2. The first call → `pending`.
    3. Run a `CorrelatedSimpleWorker` in burst mode on `health`.
    4. The next call → `ok`.
  - A worker registered only on `health` doesn't count as a main worker → `workers: none`.
  - Stale: write `pending_since` = Redis time − 121 s directly → `stale`/503 (Redis time can't be
    controlled).
  - Correlation: a job enqueued via `enqueue()` inside a request context runs under
    `CorrelatedSimpleWorker`, and its JSON log lines carry that `job_id` and `request_id`.
  - The response body has exactly the allowed keys and values; `Cache-Control: no-store` is set.
- Note: `SimpleWorker` doesn't heartbeat while a job runs, so integration timing doesn't reflect
  the forking worker. Timing logic is covered by the pure-function tests.
- Research-specific checks (§10.2): none apply.

## Decisions (maintainer, 2026-11-24)
1. `worker_ttl = 60` on `CampnetWorker`.
2. Separate health worker in this slice (Compose `worker-health`, queue `health` only); the
   main `worker` serves `default` only.

## Operating notes
- `GET /api/v1/health/worker` is safe to poll. Alert on **503 only**. `pending` (200) is normal
  on the first call after an idle period and resolves within seconds.
- `workers: none`: the main `worker` container is down (detected within about 2 min).
  `jobs: stale`: the canary hasn't run for 120 s (usually `worker-health` is down).
- `worker-health` gets only `APP_ENV`, `LOG_LEVEL` and `REDIS_URL`: no DB/S3 credentials.

## Risks
- During a long `worker-health` outage, expired canaries leave up to ~2 dead job IDs per minute
  in the `health` list until a worker drains them (RQ skips missing jobs). Harmless.
- The canary no longer proves the *main* worker executes jobs, only that it is alive. A stuck
  main-worker job is bounded by per-job `job_timeout` (M2/M3 must set realistic ones).
- One more container in Compose (small; same image).
- `Worker.all()` does one `HGETALL` per worker on each call; fine at our scale. The canary
  enqueue is rate-limited globally.

## Outcome
- Built as designed. Changes from the original design, all from the diff review:
  - log IDs stored under private record attributes (RQ `extra={"job_id"}` collision);
  - live workers counted from RQ's registry set (`Worker.all` mutated the request client's
    timeout);
  - a lock-held fallback for concurrent first calls;
  - compare-and-delete for `pending_since`;
  - `worker-health` without `env_file`.
- Tests: 100 pass (unit + integration on real Redis/Postgres). Manual runs of the forking
  worker: a successful job logs `job_id` + `request_id`; a failing job lands in
  `FailedJobRegistry` with a single-line error and no horse crash.
- Not verified: the Compose stack (no Docker access here). To verify:
  1. `docker compose up --build -d`; both workers register (`rq:workers:default`,
     `rq:workers:health`).
  2. `curl -si localhost:8000/api/v1/health/worker`: `pending`, then `ok`.
  3. `docker compose stop worker-health` → 503 `jobs: stale` within about 2.5 min.
  4. `docker compose stop worker` → 503 `workers: none` within about 2 min.
- Docker smoke check (2026-11-24, via `sg docker`): passed. Measured: `worker-health` down →
  503 `stale` after 140 s; main worker SIGKILLed → 503 `workers: none` after 120 s; clean stop
  → immediate; recovery after restart ≤ 10 s.
- Added after the smoke check: `restart: unless-stopped` on `backend`, `worker` and
  `worker-health`. A worker that exits on its own was restarted by Docker within 2 s.
  `docker kill`/`docker compose stop` count as manual stops and are not restarted (by design).
- Deferred: `processing_jobs` table (M2-05); recovery of jobs left "started" by a killed worker
  (M2-05); a Compose `healthcheck:` for the workers; a
  response schema for health endpoints.
