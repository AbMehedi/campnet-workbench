# M1-05 debug notes: worker health and job logs

Quick reference for when `/api/v1/health/worker` says something surprising, or when worker logs
don't look right. Plan: [0004](../plans/0004-worker-health.md).

---

## 1. Mental model in 30 seconds

```
API  GET /health/worker
  ├─ read  campnet:health:canary:last_ok / pending_since
  ├─ if last_ok >= pending_since → compare-and-delete pending_since
  ├─ SET lock NX EX 30 → if won: SET pending_since NX, enqueue canary on "health"
  ├─ count live main workers: SMEMBERS rq:workers:default + EXISTS each key
  └─ evaluate → {"status", "checks": {"workers", "jobs"}}

worker-health (python -m app.worker --queue health)
  └─ runs canary() → SET campnet:health:canary:last_ok <redis TIME> EX 86400

worker (python -m app.worker --queue default)
  └─ only needs to be *alive* (registry key refreshed every 45 s idle / 30 s busy)
```

- `workers` = **is the main worker alive?** It comes from RQ's registry. It does *not*
  prove the main worker can run jobs.
- `jobs` = **does enqueue → execute work end to end?** It comes from the canary on the
  separate `worker-health` process.
- All times come from Redis `TIME`, never container clocks.

## 2. Reading the response

| `status` | `workers` | `jobs` | HTTP | Meaning | First thing to check |
|---|---|---|---|---|---|
| ok | ok | ok | 200 | Healthy | — |
| pending | ok | pending | 200 | Canary queued, not yet run (normal on the first call after idle) | Call again after 5 s. If it's still `pending` after ~30 s, see §3.2 |
| degraded | none | * | 503 | No live main worker | §3.1 |
| degraded | ok | stale | 503 | Canary hasn't run for >120 s | §3.2 |
| degraded | unknown | unknown | 503 | Redis or RQ call failed in the API | §3.3 |

Alert on **503 only**.

## 3. Symptom → cause → what to run

All commands assume the Compose stack from the repo root. App Redis is DB **0**; integration
tests use DB **15**.

```sh
alias rc='docker compose exec -T redis redis-cli -n 0'
```

### 3.1 `workers: none`
```sh
docker compose ps worker                     # is the container running?
docker compose logs --tail 50 worker         # crashed at startup? (settings, Redis URL)
rc SMEMBERS rq:workers:default               # registered worker keys
rc EXISTS <each key above>                   # 0 = key expired → counted as dead
rc TTL <key>                                 # ≤120 when idle, ≤90 while a job runs
```
- The container is up but the set is empty: the worker was started without `--queue default`,
  or it was started on another queue. Check the `command:` in `compose.yaml`.
- The key is in the set but `EXISTS` = 0: the worker died within the last ~2 min, or it is
  wedged and has stopped refreshing. Restart it.
- A worker registered on `health` only does **not** count. That's intended.

### 3.2 `jobs: pending` that won't clear, or `jobs: stale`
```sh
docker compose ps worker-health
docker compose logs --tail 50 worker-health
rc GET campnet:health:canary:last_ok        # epoch seconds of last success
rc GET campnet:health:canary:pending_since  # oldest unanswered canary
rc TTL campnet:health:canary:lock           # >0 = a canary was enqueued <30 s ago
rc LLEN rq:queue:health                     # canaries waiting (expired ones get skipped)
rc SMEMBERS rq:workers:health               # is anyone serving the health queue?
rc TIME                                     # "now" as the endpoint sees it
```
Compute the ages: `now - last_ok` ≤ 120 → ok; `now - pending_since` ≤ 120 → pending.

- `rq:workers:health` is empty: `worker-health` isn't running or listens on the wrong queue.
- The worker runs, but the canary fails: look for an `ERROR` line from `rq.worker` in the
  `worker-health` logs, and check `rq:failed:health` (`rc ZRANGE rq:failed:health 0 -1`).
- `pending_since` is very old and never clears: `last_ok` is never written. The canary isn't
  running (see above), or it writes to a different Redis DB than the API reads. Compare the
  `REDIS_URL` values.
- After a long outage, `LLEN rq:queue:health` can show dead canary IDs (about 2 per minute).
  That's harmless; RQ skips jobs whose key has expired.

### 3.3 `workers: unknown`, `jobs: unknown`
The API couldn't talk to Redis (or RQ raised). The API log has a warning that shows the
exception **type** only (never the message, which can contain URLs):
```sh
docker compose logs backend | jq -c 'select(.message=="worker health check failed")'
```
Then check `GET /api/v1/health/ready`. If `queue: unavailable` shows there too, it's Redis.

### 3.4 Resetting health state (safe, dev only)
```sh
rc DEL campnet:health:canary:lock campnet:health:canary:pending_since campnet:health:canary:last_ok
```
The next call will be `pending`, then `ok`.

## 4. Logs: following a request into its job

Every JSON line has `request_id` and `job_id` (both null when not applicable).

```sh
# all worker lines for one job
docker compose logs --no-log-prefix worker | jq -c 'select(.job_id=="<job-id>")'

# from an API request to the job(s) it enqueued
docker compose logs --no-log-prefix backend worker | jq -c 'select(.request_id=="<req-id>")'

# failures only
docker compose logs --no-log-prefix worker | jq -c 'select(.level=="ERROR")'
```
Expected:
- "Job OK", "Successfully completed", and the failure `ERROR` line all carry `job_id`.
- The dequeue line ("default: <id>") and worker start/stop lines don't. They're logged outside
  the job context, and the ID appears in the message anyway.
- `rq.*` messages are cut to their first line outside `APP_ENV=development` (no tracebacks or
  exception text). In development you get a `traceback` field instead.

## 5. Running pieces by hand

```sh
cd backend
# a worker on the host against the Compose Redis
REDIS_URL=redis://localhost:6379/0 uv run python -m app.worker --queue health

# the endpoint
curl -si localhost:8000/api/v1/health/worker

# tests
uv run pytest -q tests/unit/test_worker_health.py
export TEST_DATABASE_URL="postgresql+psycopg://campnet:<pw>@localhost:5432/postgres"
export TEST_REDIS_URL=redis://localhost:6379/15
uv run pytest -q tests/integration/test_worker_health.py
```
Never point `TEST_REDIS_URL` at DB 0. The harness refuses, and the tests flush the DB.

## 6. Traps we already hit (watch for regressions)

| Trap | Symptom | Guard |
|---|---|---|
| **Log-record attribute collision.** RQ logs failures with `extra={"job_id": ...}`. If the record factory sets `record.job_id`, logging raises `KeyError`. | A failing job kills the work horse ("Work-horse terminated unexpectedly"), the real error is lost, and `SimpleWorker` quits. | The factory uses `campnet_request_id` / `campnet_job_id`. Tests: `test_library_extra_job_id_does_not_collide`, `test_failing_job_is_recorded_and_worker_survives`. **Never add a factory attribute with a common name.** |
| **Building `rq.Worker` objects on the request Redis client** (`Worker.all`, `Worker(...)`). | The constructor raises the shared client's `socket_timeout` from 2 s to ~415 s, so `/ready` can hang for minutes. | Count workers with `SMEMBERS` + `EXISTS`. Test: `test_request_client_keeps_short_timeout`. Only use `rq.Worker` with a dedicated connection. |
| **Idle heartbeat ≠ liveness.** An idle RQ worker refreshes only every `worker_ttl - 15` s. | With the default ttl (420), an idle worker looks dead for minutes. | `worker_ttl = 60` and key existence (not `last_heartbeat`). |
| **Polling keeps `pending` alive.** | A hung health worker reports `pending` (200) forever. | `pending_since` is set with `NX` (keeps the oldest). Test: `test_polling_cannot_keep_pending_alive`. |
| **Concurrent first calls.** | A spurious 503 right after idle. | Lock-held fallback → `pending`. Test: `test_concurrent_call_holding_lock_reports_pending`. |
| **RQ 3 option names.** | `enqueue_call(..., job_timeout=...)` raises `TypeError` (that name only exists on `Queue.enqueue`). | Our `enqueue()` helper uses `enqueue_call`: pass `timeout=`. |
| **Job meta written after enqueue.** | The worker can pick up the job before `request_id` is saved. | `enqueue()` passes `meta=` at creation. Always enqueue through `app.processing.queues.enqueue`. |

## 7. Environment notes for this machine

- `docker` commands fail with `permission denied ... /var/run/docker.sock` for the agent session.
  Your user isn't in the `docker` group in that shell. Run the Compose steps yourself, or
  `sudo usermod -aG docker $USER` and log in again.
- The Compose stack's Postgres (5432) and Redis (6379) are on localhost, so host-side tests
  work without Docker CLI access.
- `.env` sets `APP_ENV=development` → tracebacks appear in logs. Never use it with real data
  (ADR 0003).

## 8. Restart behaviour

`backend`, `worker` and `worker-health` have `restart: unless-stopped`:
- The process crashes or exits on its own → Docker restarts it (verified: back within 2 s).
- `docker compose stop` / `docker kill` → treated as a manual stop, **not** restarted. So to
  simulate a crash for testing, make the process exit from inside instead:
  `docker compose exec -T worker python -c 'import os,signal; os.kill(1, signal.SIGTERM); os.kill(1, signal.SIGTERM)'`
- `docker compose ps` → the `RestartCount` field (`docker inspect -f '{{.RestartCount}}' <id>`)
  climbing means a crash loop: check the logs.

## 9. Smoke check (passed 2026-11-24; rerun after changes)

1. `docker compose up --build -d`
2. `rc SMEMBERS rq:workers:default` and `rc SMEMBERS rq:workers:health` → one key each.
3. `curl -s localhost:8000/api/v1/health/worker` → `pending`, then `ok` a few seconds later.
4. `docker compose stop worker-health` → 503 `jobs: stale` within ~2.5 min. Start it again → `ok`.
5. `docker compose stop worker` → 503 `workers: none` within ~2 min. Start it again → `ok`.
