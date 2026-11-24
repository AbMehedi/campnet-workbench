# M2-04a — Import chunk: decide each record's outcome and store it

Status: **approved by the maintainer, 2026-11-24** (advisor review applied; the four open
questions were answered: keep the ID on rejected rows, `hide_parameters=True` now, accept the
size, split 04b later). Branch `feat/M2-04a-import-chunk`, from `main`.

> **Renumbered after merge (2026-11-24):** M2-04b was split again. Below, "M2-04b" means M2-04b
> (`finalize_batch`) or M2-04c (`run_import`, chunking, retry, concurrency), and "M2-04c"
> (fixtures, CLI) means M2-04d.

Part of [M2-implementation.md](M2-implementation.md), step 5. That step is split in two by who
owns the transaction (decided with the maintainer, 2026-11-24):

- **M2-04a (this plan):** repositories, `verify_batch_adapter`, `import_chunk`. None of them
  commits, so they are tested on the existing rolled-back `db_session` fixture.
- **M2-04b (next plan):** `finalize_batch`, `run_import`, chunking by record count **and payload
  bytes**, retry idempotency, per-project concurrency, and the `committed_sessionmaker` fixture.
  `finalize_batch` moved there on 2026-11-24 (maintainer's choice) to keep both parts near the
  size rule.

The roadmap's old M2-04a (fixtures, demo generator, dev CLI) became M2-04c, now **M2-04d**.

## Goal
Given one chunk of parsed records, an adapter and an import batch, decide the outcome of every
record (`accepted`, `duplicate`, `rejected`) and write the raw records and the posts. Computing
the batch results (`finalize_batch`) is M2-04b. The raw payload is stored as parsed and never
changed. No job, no HTTP, no commit.

## Decisions (maintainer, 2026-11-24)
1. **`content_changed` baseline = the original post.** A duplicate is compared with the
   `content_sha256` of the raw record that created the post, never with the latest duplicate.
   Posts are immutable, so the baseline is the one fixed point. Scrapes 1, 2, 3 where 2 and 3
   equal each other but differ from 1: scrape 2 → `true`, scrape 3 → `true`. Recorded in ADR
   0006 §3 by this slice.
2. **Rejected records never count as an occurrence of their key.** A rejected record may carry
   a `source_record_id` (the adapter keeps it for the report). It is not entered in the
   in-batch baseline map and is not looked up in the database. A valid record after a rejected
   one with the same ID is `accepted` and gets a post. Recorded in ADR 0006 §3. This makes the
   ADR §4 sentence "a rejected record has no `source_record_id`" untrue, see open question 1.
3. **Split in two** (above), byte cap in M2-04b.

## Files
- `backend/tests/support/apify_records.py` (new): **first commit, mechanical move, no renames**
  of `DROP`, `_apply`, `_photo`, `_record` and the constants they use (`MIXED_TEXT`, `POST_ID`,
  `PAGE_ID`, `PUBLISHED`) out of `tests/unit/test_adapter_apify_facebook_posts.py`, which imports
  them. M2-04a's integration tests and M2-04c's fixtures reuse them; importing from a test
  module is fragile. `MIXED_TEXT` already exists in `tests/integration/helpers.py`: keep one
  definition and import it from the other. The moved names keep their leading underscore
  (no renames); a one-line comment says so.
- `backend/app/ingestion/issues.py`: add `FileErrorCode.ADAPTER_MISMATCH` (codes are only added).
- `backend/app/repositories/__init__.py`, `posts.py`, `raw_records.py`
- `backend/app/services/__init__.py`, `imports.py`
- `backend/tests/integration/test_import_service.py`
- `backend/app/db/session.py`: `create_engine(..., hide_parameters=True)` (open question 2).
- `docs/architecture/decisions/0006-…md`: amend §3 (decisions 1 and 2) and §4 (a rejected row
  may carry the adapter's `source_record_id`; only the service keeps posts from referencing
  it; open question 1) with an "Amended" line.
- `docs/plans/ROADMAP.md`: split M2-04 into 04a/04b, rename the old 04a to 04c, tick 04a when
  done. `M2-implementation.md`: the same labels in the checklist and the step 6 heading, and a
  note that `find_by_source_ids` returns `dict[str, str]` (source ID → content hash), not the
  `(post_id, sha)` tuple written in step 5.

## API
Service functions take a `Session` and never commit.

```python
@dataclass(frozen=True, slots=True)
class ChunkResult:
    accepted: int
    duplicate: int
    rejected: int

def verify_batch_adapter(session: Session, batch: ImportBatch, adapter: SourceAdapter) -> None
def import_chunk(session: Session, *, batch: ImportBatch, adapter: SourceAdapter,
                 records: Sequence[ParsedRecord]) -> ChunkResult
```

### `verify_batch_adapter`
Loads the batch's data source (one primary-key query) and raises
`ImportFileError(ADAPTER_MISMATCH)` unless all hold:
`batch.adapter == adapter.adapter_id`, `batch.adapter_version == adapter.version`,
`data_source.adapter == adapter.adapter_id` and
`data_source.source_platform == adapter.source_platform`. The error's `str()` is the code only.
Without this check a wrong platform would surface as a chunk-level FK violation.

### `import_chunk`, in order
1. `SELECT pg_advisory_xact_lock(hashtextextended('campnet.import:' ||
   CAST(:project_id AS text), 0))`:
   serializes imports per project, so "select existing, then insert" can't race. A hash
   collision between two projects only serializes them needlessly. This relies on the engine's
   default **READ COMMITTED** isolation (each statement sees a fresh snapshot, so the select
   after the lock sees the previous holder's commit); under REPEATABLE READ the snapshot would
   be taken before the lock. M2-04b's concurrency test covers it.
2. `verify_batch_adapter` (nothing is written if it raises).
3. For each record, in file order:
   - parser issue (`payload is None`) → `rejected`; issues `[issue.to_json()]`; `payload`,
     `payload_sha256`, `source_record_id`, `content_sha256` all NULL. `payload is None` implies
     an issue only by convention, so a record with neither raises a fixed-message error
     (rule 6) instead of being guessed at.
   - otherwise `adapter.normalize(payload)`; **all** issues (warnings too) are stored as
     `[i.to_json() for i in issues]`; `payload_sha256 = canonical_json_sha256(payload)`.
     An error issue → `rejected`, `content_sha256` NULL, `source_record_id` as the adapter
     returned it (may be NULL).
4. **One** query for existing keys of the non-rejected records:
   `posts.find_by_source_ids(session, project_id, platform, ids) -> dict[str, str]`, mapping the
   source ID to the `content_sha256` of the post's raw record (the N+1 guard). The query uses
   `source_record_id IN (…)` with the IDs de-duplicated and sorted, and is **skipped when there
   are no candidates**. The initial `baseline` map is that result.
5. Decide, in file order, for non-rejected records:
   - key in `baseline` → `duplicate`, `content_changed = (record sha != baseline[key])`;
   - otherwise → `accepted`, and `baseline[key] = record sha` (so a later duplicate in the same
     chunk compares with the first occurrence, which is the post's raw record).
   Rejected records never read or write `baseline` (decision 2).
6. Insert raw records with Core `insert(RawRecord)` and a list of dicts, ids from
   `uuid.uuid7()` generated app-side. Then insert posts for the accepted ones:
   `project_id`, `data_source_id` and `language_tag` from the batch, `source_platform` from the
   adapter, `raw_record_id` the accepted raw record, the rest from `NormalizedPost`. Raw records
   before posts (the FK). **An insert with an empty list is skipped** (SQLAlchemy may otherwise
   run an INSERT with no values): an empty chunk, and a chunk with no accepted record, are valid.
7. Return the counts.

Earlier chunks of the same batch are already in the database, so step 4 finds them: a record
that repeats a key from an earlier chunk is a `duplicate` of that post.

`import_chunk` is **not idempotent**: replaying a chunk (same `record_index`) raises
`uq_raw_records_batch_index`. Retry safety is `run_import`'s job (M2-04b, via
`existing_record_indexes`). It also does not refuse a batch that already has `completed_at`;
M2-04b added that guard: `import_chunk` now raises `ImportBatchStateError` for a missing or
finalized batch, checked in the database right after the lock.

## Rules that must hold (AGENTS.md)
- Rule 4: raw payloads are inserted once and read back equal to the parsed input; no UPDATE or
  DELETE anywhere in the new code.
- Rule 6: `ChunkResult` and `ImportFileError` carry counts and codes only; never record values,
  post text or paths. Adapter exceptions propagate unchanged. **Database errors from the
  inserts** (`IntegrityError`, `DataError`) would print the SQL and the bound parameters, which
  include `payload`, `text_original` and `source_metadata`, and Postgres `DETAIL` can echo the
  source ID. The engine therefore sets `hide_parameters=True` (open question 2), and a test
  asserts that a replayed chunk's `str(exc)` contains none of the record's values. **This hides
  bound values only**: the SQL text stays in `str(exc)`, and Postgres `DETAIL` for
  `uq_posts_source_identity` or `fk_posts_raw_record_identity` can still print a source ID, so
  callers must not log `str(exc)` (next section).
- Rule 1: tests use synthetic records built from `tests/support/apify_records.py`.

## Tests (`test_import_service.py`, `db_session`; every negative asserts code or constraint)
- **Mixed chunk:** accepted, duplicate and rejected counts and rows; post fields come from the
  batch (`language_tag`, `data_source_id`, `project_id`, platform) and the adapter;
  `MIXED_TEXT` survives into `posts.text_original` byte for byte.
- **Raw unchanged (§10.2 #1):** each stored `payload` equals the parsed input and
  `payload_sha256 == canonical_json_sha256(input)` (synthetic payloads avoid numbers jsonb
  prints differently, such as `-0.0`); an attempted UPDATE fails with 55000, using
  `_expect_db_error` so the savepoint absorbs it.
- **Provenance fields:** `record_index` and `line_number` are stored as given.
- **Adapter-rejected record:** the payload is kept, `content_sha256` is NULL, and
  `source_record_id` is what the adapter returned.
- **Warning-only record** (no author): `accepted`, its issues stored, `author_ref` NULL.
- **Empty chunk** and **all-duplicate chunk** (zero posts): no error, counts correct.
- **Parser-issue record:** `payload`, `payload_sha256` NULL, one issue stored, no post.
- **Duplicates across batches:** a second batch with the same records: every valid record is
  `duplicate`, `content_changed=false`, no new post. A third batch with one changed `text`:
  that record is `content_changed=true`; the post is unchanged.
- **Baseline is the original (decision 1):** scrapes 1, 2, 3 (2 = 3 ≠ 1): both later scrapes
  are `content_changed=true`.
- **Duplicate inside one chunk:** first `accepted`, second `duplicate`, compared with the first.
  With a rejected record first (rejected, valid, valid): the second is `accepted` and the third
  is a `duplicate` of it, compared with the second.
- **Rejected does not count (decision 2):** a rejected record, then a valid one with the same
  `postId`: the valid one is `accepted` and has a post, and the rejected row has none. A
  rejected record whose key already has a post stays `rejected`, not `duplicate`.
- **Project scope of the key:** the same `postId` in another project is `accepted`; in the same
  project through a second data source of the same platform it is a `duplicate`.
- **Duplicate across chunks of one batch:** two `import_chunk` calls; a key repeated in the
  second is a `duplicate` of the first chunk's post.
- **Provenance consistency (not DB-enforced, step 4b):** for every post, its raw record is
  `accepted` and belongs to a batch of the post's `data_source_id`.
- **`verify_batch_adapter`:** each mismatch (platform, adapter id, adapter version, data source
  adapter) raises `ADAPTER_MISMATCH`, `str(error) == "ADAPTER_MISMATCH"`, and the `raw_records`
  and `posts` row counts are unchanged.
- **N+1 guard:** count statements with a `before_cursor_execute` listener on
  `session.connection()` (removed afterwards, since the engine is package-scoped); chunks of 5
  and of 50 distinct records issue the **same** number of statements.
- **Lock taken:** after `import_chunk`, `pg_locks` has an advisory lock with
  `pid = pg_backend_pid()` and the `hashtextextended` key. This proves the lock is taken, not
  that it serializes: savepoint tests can't show that, so M2-04b's concurrency test does.
- **No values in errors:** replaying a chunk raises `uq_raw_records_batch_index` and `str(exc)`
  contains no payload text, post text or source ID.
- The behavior under real commits (retry, concurrent imports) is **M2-04b**.

## Out of scope (M2-04b and later)
`run_import`, `finalize_batch` with `ImportBatchStateError`, `existing_record_indexes`, chunk
sizing and the byte cap, the `committed_sessionmaker` fixture, the concurrency and retry tests,
the job and HTTP layers, media (`NormalizedRecord.media` is ignored here), the fixture files and
the CLI (M2-04d).

Notes carried to the M2-04b plan (from the advisor review):
- `finalize_batch`: counts in one `SELECT count(*), count(*) FILTER (WHERE outcome = …)` with
  no `GROUP BY`, so an empty batch gives zeros; `issue_counts` as
  `coalesce(jsonb_object_agg(code, n), '{}'::jsonb)` over per-code occurrence counts from
  `jsonb_array_elements(issues)` (also a one-row aggregate); both in one
  `UPDATE … FROM … WHERE id = :id AND completed_at IS NULL`; zero rows updated raises
  `ImportBatchStateError` with a fixed message. A Core UPDATE leaves the ORM `batch` object
  stale; tests `session.refresh` it.
- `run_import` calls `verify_batch_adapter` **once before the loop**: an empty file yields no
  chunk, so a per-chunk check alone would let a mismatched batch finalize cleanly. It also owns
  the `completed_at` guard and retry safety.
- The job layer logs only the exception type, the SQLSTATE and the constraint name for a database
  error, never `str(exc)` (SQL text and `DETAIL` are not covered by `hide_parameters`).
- 04b is likely too big for one slice (finalize, run_import, byte-cap chunker, retry,
  concurrency, fixture): decide a further split when its plan is written (open question 3).

## Size
Estimate: about 140 lines of code and about 330 lines of tests, **about 450–500** after the
advisor's added cases; the first estimate (360) was too low. That is over the ~400-line rule.
`import_chunk` does not split cleanly, so the plan asks to accept it (open question 4), with the
~70-line mechanical move as a separate first commit.

## Open questions for the maintainer (answered 2026-11-24)
Answers: 1 keep the ID and amend ADR §4; 2 now; 3 decide when the 04b plan is written; 4 accept.

1. **Rejected rows and `source_record_id`.** Decision 2 keeps the adapter's `source_record_id` on
   rejected rows (it appears in the report). Then "a rejected record can never be referenced by
   a post" holds only because the service never does it; `fk_posts_raw_record_identity` would
   allow it. *Recommended:* keep the ID, amend ADR 0006 §4 to say so. The alternative stores NULL
   on rejected rows: the guarantee holds in the database, but the report loses the ID.
2. **`hide_parameters=True`** on the engine, in this slice (*recommended*: one line, rule 6) or
   in the M2-04b job layer?
3. **Split M2-04b further** (decided when its plan is written)?
4. **Size:** accept about 450–500 lines for this slice?

## Done when
- `ruff format`, `ruff check`, `mypy` and the full suite (unit and integration) pass.
- `grep -rn "update(\|UPDATE\|delete(" backend/app/services backend/app/repositories` finds
  nothing (the first UPDATE arrives with `finalize_batch` in M2-04b).
- ADR 0006 §3 and §4 record decisions 1 and 2; the roadmap is updated.
- Works in the local Docker stack: nothing here is reachable from HTTP yet, so this means the
  stack still starts, `alembic current` is at head and `/api/v1/health/ready` is ok.
