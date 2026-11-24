# M2-04b — Finalize an import batch

Status: **approved by the maintainer, 2026-11-24** (question 1: occurrences).
Branch `feat/M2-04b-finalize-batch`, from `main` (`a7f0332`, M2-04a merged).
Part of [M2-implementation.md](M2-implementation.md), step 5. The original M2-04b was split on
2026-11-24 (maintainer's choice), which renumbers the roadmap:

- **M2-04b (this plan):** `finalize_batch`, `ImportBatchStateError`, `existing_record_indexes`.
  Everything runs on the rolled-back `db_session` fixture.
- **M2-04c (next plan):** `run_import`, the record-and-byte chunker, retry, per-project
  concurrency, the `committed_sessionmaker` fixture. Decisions already taken for it are listed
  at the end.
- **M2-04d:** the old M2-04c (synthetic fixtures, demo generator, dev CLI).

## Goal
Once every record of a batch is stored, write the batch's results: the record counts, the issue
counts and `completed_at`, **once**. This is the first (and only) UPDATE in `app/services`.
`existing_record_indexes` is the read that M2-04c needs to resume a batch after a crash. No job,
no HTTP, no commit.

## Files
- `backend/app/services/imports.py`: `ImportBatchStateError`, `finalize_batch`.
- `backend/app/repositories/raw_records.py`: `existing_record_indexes`.
- `backend/app/repositories/import_batches.py` (new): `finalize`, the one UPDATE statement.
  Keeping the SQL in the repository follows the layering; the service raises the error.
- `backend/tests/integration/test_import_finalize.py` (new). A separate file keeps
  `test_import_service.py` (366 lines) from growing. It has its own few small helpers rather
  than importing from another test module.
- `docs/plans/ROADMAP.md`, `docs/plans/M2-implementation.md`: the renumbering above (done with
  this plan, docs only), then the tick when the slice is done. A note at the top of the 04a plan
  says its "M2-04b/04c" references are now 04c/04d.

## API
```python
class ImportBatchStateError(Exception): ...   # fixed message, no IDs or values

def finalize_batch(session: Session, batch_id: uuid.UUID) -> None
def existing_record_indexes(session: Session, batch_id: uuid.UUID) -> set[int]   # repository
```

### `finalize_batch`
One statement, issued from `repositories.import_batches.finalize(session, batch_id) -> bool`
(True when a row was updated):

```sql
WITH counts AS (
    SELECT count(*) AS total,
           count(*) FILTER (WHERE outcome = 'accepted')  AS accepted,
           count(*) FILTER (WHERE outcome = 'duplicate') AS duplicate,
           count(*) FILTER (WHERE outcome = 'rejected')  AS rejected
    FROM raw_records WHERE import_batch_id = :batch_id
), per_code AS (
    SELECT i ->> 'code' AS code, count(*) AS n
    FROM raw_records r CROSS JOIN LATERAL jsonb_array_elements(r.issues) AS i
    WHERE r.import_batch_id = :batch_id
    GROUP BY 1
), issues AS (
    SELECT coalesce(jsonb_object_agg(code, n), '{}'::jsonb) AS counts FROM per_code
)
UPDATE import_batches b
SET records_total = counts.total, records_accepted = counts.accepted,
    records_duplicate = counts.duplicate, records_rejected = counts.rejected,
    issue_counts = issues.counts, completed_at = now()
FROM counts, issues
WHERE b.id = :batch_id AND b.completed_at IS NULL
RETURNING b.id
```

- Both CTEs are one-row aggregates with no `GROUP BY` at the top level, so an **empty batch**
  gives zero counts and `{}`, never NULL. That is what `ck_import_batches_results_all_or_none`
  needs: either all result columns are NULL or none is. (`jsonb_object_agg` over zero rows
  returns NULL; the `coalesce` handles it.)
- `completed_at IS NULL` is the guard: a second finalize updates zero rows. The service then
  raises `ImportBatchStateError("the import batch does not exist or is already finalized")`.
  One fixed message for both cases; the message has no ID (rule 6).
- The counts are **derived from `raw_records`**, not from the `ChunkResult`s, so they stay right
  after a crash, a retry or a resumed run. `ck_import_batches_record_counts` checks that the
  total equals the sum.
- `issue_counts` counts **occurrences** of each code over all stored issues, warnings and errors
  (decided: question 1). `count(*)` is bigint, which `jsonb` stores as a number and Python
  reads back as `int`.
- `RETURNING b.id` tells the repository whether a row was updated (`rowcount` isn't typed on
  `Result`).
- An issue without a `code` makes `jsonb_object_agg` fail (NULL key) and leaves the batch
  unfinalized. That is deliberate: the app always writes `code`, and a malformed row should
  fail loudly, not be skipped.
- Call it only after every chunk is committed: its counts read a snapshot taken when the
  statement starts. `run_import` (M2-04c) guarantees the order.
- A Core `UPDATE` leaves an already-loaded `ImportBatch` stale; the caller refreshes it (the
  tests do `session.refresh`). The function doesn't commit and doesn't return the counts.
- It writes only the result columns. It never touches `raw_records` or `posts`.
- `now()` is the transaction's start time. That's fine for "when the import finished" because
  `run_import` runs `finalize_batch` in its own short transaction (M2-04c).

### `existing_record_indexes`
`SELECT record_index FROM raw_records WHERE import_batch_id = :id` returned as a `set[int]`. At
most 100 000 integers (the import limit). It includes rejected records: they have a row too.

### `import_chunk` guard (added after the advisor review, maintainer's choice, 2026-11-24)
Right after taking the advisory lock, `import_chunk` calls `repositories.import_batches.is_open`
(`SELECT id … WHERE id = :id AND completed_at IS NULL`) and raises `ImportBatchStateError` (same
fixed message) when the batch is missing or finalized. It reads the database, not the loaded
`ImportBatch`, which can be stale. Without it, raw records could be added after finalize and the
stored counts would no longer match `raw_records`. It adds one cheap statement per chunk.
`run_import` still refuses a finalized batch before doing any work (M2-04c).

## Rules that must hold (AGENTS.md)
- Rule 4: `finalize_batch` updates `import_batches` result columns only, and only once
  (`completed_at IS NULL`). Raw records and posts are not touched; a test checks their row counts
  and that nothing triggers `campnet_reject_modification()`.
- Rule 5: the guard is in the statement, not in a read-then-write in Python, so two finalizers
  cannot both succeed.
- Rule 6: the error message is fixed. Nothing in the result or the error contains a code's
  record, a payload or an ID.

## Tests (`test_import_finalize.py`, `db_session`; every negative asserts the exception type
and its fixed message)
- **Mixed batch** built with `import_chunk` (accepted, duplicate, rejected by the parser,
  rejected by the adapter, a warning-only record): after `finalize_batch` and `session.refresh`,
  `records_*` match, `records_total` is the sum, `issue_counts` equals the expected
  `{code: occurrences}`, `completed_at` is set.
- **Empty batch** (no records): zeros, `{}`, `completed_at` set, no constraint error.
- **Records without any issue:** `{}`, not NULL.
- **Occurrences:** two records with the same code, and one record with two different codes, give
  `{code: 2, …}` as expected.
- **A code repeated inside one record** (stored directly, since no adapter path repeats a code)
  counts each time. This test fails if the SQL counts records instead of occurrences.
- **Batch isolation:** a second batch in the same project, with its own records, does not change
  the first batch's counts, and finalizing one leaves the other unfinalized.
- **Only result columns change:** every other `import_batches` column is equal before and after.
- **`raw_records` and `posts` untouched:** row counts equal before and after.
- **`import_chunk` guard:** a finalized batch is refused with the fixed message and no row or
  column changes; a finalize the loaded ORM object doesn't know about (no refresh) is still
  refused; an unknown batch is refused.
- **Second finalize** raises `ImportBatchStateError` with the fixed message, and the stored
  counts and `completed_at` do not change.
- **Unknown batch id** raises the same error.
- **One statement:** `finalize_batch` issues the same number of statements for a batch of 5
  records and a batch of 50 (counted as in the 04a N+1 test).
- **`existing_record_indexes`:** empty batch → `set()`; after a chunk with accepted, duplicate and
  rejected records → all their `record_index` values; another batch's indexes are not included.

## Out of scope
`run_import`, chunking, the `committed_sessionmaker` fixture, concurrency and retry tests, the
job and HTTP layers (all M2-04c and later). `finalize_batch` doesn't check that every expected
record was imported: it doesn't know the expected number; `run_import` does.

## Open questions for the maintainer (answered 2026-11-24)
Answer: 1 occurrences.

1. **What `issue_counts` counts.** *Recommended:* occurrences (a record with the same code
   twice counts twice), simple and exact for the report. The alternative counts **records
   affected** per code (`count(DISTINCT r.id)`), which answers "how many records have this
   problem". Which one should the validation report show?
2. **Size.** About 55 lines of code (SQL, service, repository) and about 170 lines of tests:
   about 225, under the 400-line rule. (Built: about 85 lines of code and 245 of tests,
    including the `import_chunk` guard.)

## Done when
- `ruff format`, `ruff check`, `mypy` and the full suite (unit and integration) pass.
- `grep -rn "update(\|UPDATE\|delete(" backend/app/services backend/app/repositories` finds only
  the statement in `repositories/import_batches.py` (and the word in comments).
- The roadmap and the umbrella plan are renumbered and M2-04b is ticked.
- Works in the local Docker stack: nothing here is reachable from HTTP yet, so this means the
  migration head is unchanged (there is no migration) and the stack is healthy.

## Decided for M2-04c (maintainer, 2026-11-24; its own plan comes after this slice)
- `ParsedRecord` gets `byte_size: int` (the record's bytes as read; 0 when no bytes were read,
  for example a record over the 1 MiB limit). This is a parser change in M2-04c, where the
  chunker needs it, not here.
- A chunk ends at **500 records or 16 MiB**, whichever comes first. A single record always fits
  a chunk of its own (the parser limit is 1 MiB).
- `run_import` keeps the `on_chunk(session, processed)` hook, called inside each chunk's
  transaction, with one test. M2-05a uses it for the heartbeat.
- A failing chunk re-raises; earlier chunks stay committed and the batch stays unfinalized. No
  per-batch lock: two workers on one batch fail on `uq_raw_records_batch_index`, and M2-05a's
  `queued → running` transition prevents it.
- `run_import` resolves the adapter with `get_adapter(batch.adapter, batch.adapter_version)`
  (unknown → `ADAPTER_UNAVAILABLE`), calls `verify_batch_adapter` once before the loop, and
  refuses a completed batch before doing any work.
- It loads `existing_record_indexes` once at the start, and the job layer logs only the
  exception type, the SQLSTATE and the constraint name for a database error (04a plan).
- The tests include the READ COMMITTED assumption and a mid-run failure.
