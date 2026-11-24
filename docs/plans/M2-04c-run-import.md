# M2-04c — Run an import: chunking, retry, per-project concurrency

Status: **approved by the maintainer, 2026-11-24** (one slice in two commits; `on_chunk` gets the
total stored). Branch `feat/M2-04c-run-import`, from
`main` (`f0ed85b`, M2-04b merged).
Part of [M2-implementation.md](M2-implementation.md), step 5. M2-04a (`import_chunk`) and
M2-04b (`finalize_batch`) are merged. Most decisions below were taken with the maintainer on
2026-11-24 (see the end of [M2-04b](M2-04b-finalize-batch.md)); the open questions are new.

## Goal
Given a batch and a stream of parsed records, import them in committed chunks, resume after a
crash without duplicating anything, and finalize the batch. This is the first code that owns
transactions, so it is also where the real-commit behavior is tested: retry, per-project
serialization and the READ COMMITTED assumption. No job, no HTTP, no storage: the caller passes
the records.

## Files
- `backend/app/ingestion/parsers.py`: `ParsedRecord.byte_size` (one field, one construction).
- `backend/app/ingestion/chunking.py` (new): `chunk_records`, pure.
- `backend/app/services/imports.py`: `run_import`.
- `backend/tests/integration/conftest.py`: the `committed_sessionmaker` fixture.
- `backend/tests/unit/test_chunking.py` (new), a few lines in `test_parsers.py`,
  `backend/tests/integration/test_import_run.py` (new).
- `docs/plans/ROADMAP.md`, `M2-implementation.md`: tick M2-04c; update step 5's `run_import`
  paragraph to the as-built signature.

## API

### `ParsedRecord.byte_size`
```python
@dataclass(frozen=True)
class ParsedRecord:
    index: int
    line_number: int | None
    payload: dict[str, object] | None
    issue: Issue | None
    byte_size: int = 0   # bytes of the record as read; 0 when it was rejected (no payload kept)
```
Set to `len(raw)` on the one path that returns a payload (`_decode_record`, last line). A
rejected record has no stored payload, so its size doesn't matter for a chunk's weight. The
default keeps the five test constructions working; a test asserts both formats report the byte
length of each accepted element.

### `chunk_records`
```python
MAX_CHUNK_RECORDS = 500
MAX_CHUNK_BYTES = 16 << 20   # 16 MiB

def chunk_records(records: Iterable[ParsedRecord], *, max_records: int = MAX_CHUNK_RECORDS,
                  max_bytes: int = MAX_CHUNK_BYTES) -> Iterator[list[ParsedRecord]]
```
Streams: it holds at most one chunk. A chunk is closed when it has `max_records` records, or when
adding the next record would pass `max_bytes` and the chunk is not empty. A record bigger than
`max_bytes` (the parser caps a record at 1 MiB, so only with a small test value) gets a chunk of
its own. Never yields an empty chunk. Raises `ValueError` for a non-positive limit.

### `run_import`
```python
def run_import(
    session_factory: sessionmaker[Session],
    batch_id: uuid.UUID,
    records: Iterable[ParsedRecord],
    *,
    on_chunk: Callable[[Session, int], None] | None = None,
    max_records: int = MAX_CHUNK_RECORDS,
    max_bytes: int = MAX_CHUNK_BYTES,
) -> None
```
The caller's `records` is consumed once, lazily. The results are on the batch row afterwards.

1. **Check, in its own short transaction:**
   - load the batch; `is_open` false (missing or finalized) → `ImportBatchStateError`, and
     `records` is **not consumed**;
   - `get_adapter(batch.adapter, batch.adapter_version)`; `UnknownAdapterError` →
     `ImportFileError(ADAPTER_UNAVAILABLE)`;
   - `verify_batch_adapter` **once, before the loop**: an empty file produces no chunk, so a
     per-chunk check alone would let a mismatched batch finalize cleanly;
   - `done = existing_record_indexes(...)`, loaded once (at most 100 000 integers).
2. **Chunks:** `chunk_records(r for r in records if r.index not in done)`. For each chunk,
   `with session_factory.begin() as session:` reload the batch (`session.get`, so no stale
   object), call `import_chunk` (which takes the project lock and re-checks `is_open`), then
   `on_chunk(session, stored)`, where `stored` is the number of records of this batch stored
   after the chunk, earlier runs included. `on_chunk` runs **inside the chunk's transaction**: an
   exception from it rolls the chunk back. M2-05a will use it for progress and the heartbeat.
3. **Finalize:** `with session_factory.begin() as session: finalize_batch(...)`.
4. **Failure:** anything raised propagates unchanged after that chunk's rollback. Earlier chunks
   stay committed and the batch stays unfinalized (`completed_at` NULL), so the caller can run it
   again. The job layer logs only the exception type, the SQLSTATE and the constraint name for a
   database error (M2-04a plan, rule 6); `run_import` doesn't log.

**Resuming gives the same result as an uninterrupted run.** A chunk commits whole, so a skipped
index means its record is stored with its final outcome. A record after the crash point sees the
earlier posts through `find_by_source_ids`, exactly as it would have seen them in the same run
(duplicate of the original post, `content_changed` against it), so chunk boundaries don't change
outcomes.

No per-batch lock: two workers on one batch fail on `uq_raw_records_batch_index` (a safe
failure, nothing is overwritten) and M2-05a's `queued → running` transition prevents it.

### `committed_sessionmaker` fixture
`get_sessionmaker()` on the package test DB, for code that owns its transactions. After each
test it empties every table except `alembic_version`:
`TRUNCATE <all metadata tables> RESTART IDENTITY CASCADE`, derived from `Base.metadata` so a new
table is never forgotten, and guarded by `is_test_database_url(settings.database_url)`.
`TRUNCATE` is not blocked by the append-only triggers (ADR 0006 §2), which is exactly why it is
guarded. A helper creates a committed project, data source and batch.

## Rules that must hold (AGENTS.md)
- Rule 4: no new UPDATE or DELETE outside `finalize_batch`; the grep check in "Done when" still
  finds only that statement. Raw records read back equal the parsed input after a resumed run.
- Rule 5: the server decides the workflow state: refusing a finalized batch is in the database
  (`is_open`, the `completed_at IS NULL` guard), not in the caller.
- Rule 6: errors carry codes only; `run_import` neither logs nor wraps database errors.
- Rule 1: synthetic records only (`tests/support/apify_records.py`).

## Tests
Unit (`test_chunking.py`, `test_parsers.py`):
- chunks of exactly `max_records`, a short last chunk, empty input gives no chunk;
- the byte limit closes a chunk early; a record over the limit alone; a record that exactly fills
  the limit; the order and every record preserved (concatenating chunks equals the input);
- it is lazy (a generator that raises after N items yields the first chunk first);
- non-positive limits raise;
- `byte_size` equals the element's byte length in JSON and JSONL (with Bangla, ZWJ/ZWNJ and an
  emoji, where bytes ≠ characters), and is 0 for rejected records.

Integration (`test_import_run.py`, `committed_sessionmaker`; negatives assert type and message):
- **Full run:** a mixed file over several small chunks gives the expected raw records, posts and
  batch counts; payloads equal the input; the batch is finalized; an UPDATE on a raw record fails
  with 55000.
- **Resume after a failure:** `on_chunk` raises on the second chunk; the first chunk is committed,
  the second is not (proves `on_chunk` shares the transaction), the batch is unfinalized. Running
  again with the same records completes it, with no duplicate raw record or post. The final
  outcomes equal an uninterrupted run of the same file in a second project.
- **Retry of a finished run** and **a finalized batch** raise `ImportBatchStateError` before the
  records are consumed (a generator that records whether it was started).
- **Unknown adapter** → `ADAPTER_UNAVAILABLE`; **platform mismatch with an empty file** →
  `ADAPTER_MISMATCH`, nothing written and the batch not finalized.
- **`on_chunk`:** called once per chunk with the running stored count, and the count includes
  records from an earlier run.
- **Empty file:** finalizes with zeros.
- **READ COMMITTED assumption:** `SHOW transaction_isolation` on a session from the factory is
  `read committed`.
- **Per-project serialization (deterministic):** one thread opens a transaction, calls
  `import_chunk` for batch A (takes the lock) and waits; a second thread runs `run_import` on
  batch B with an overlapping record; B does not finish while A's transaction is open, and after A
  commits B finishes and sees A's post as its duplicate (the baseline query after the lock sees
  A's commit). Uses timeouts; no sleeps beyond a bounded wait.
- **Overlap stress:** two threads run `run_import` on two batches of the same project with
  overlapping IDs and small chunks: exactly one post per key, no unique violation, and accepted
  counts across both batches sum to the number of distinct keys. Another project is not blocked.

## Out of scope
The job (`processing_jobs`, heartbeat, stale recovery) and the HTTP layer (M2-05), storage and
reading the file (M2-06), media registration (M2-07a), the fixtures and CLI (M2-04d). Verifying
that the `records` stream matches the stored file (its hash) belongs to the job that opens the
file.

## Size
About 110 lines of code (parser 2, chunker 25, `run_import` 50, fixture 30) and about 330 lines
of tests: **about 440**, over the 400-line rule. Open question 1.

Built: about 125 lines of code and about 475 of tests (**about 600**): the integration file alone
is 389 lines, more than the 330 estimated for all tests.

## Open questions for the maintainer (answered 2026-11-24)
Answers: 1 one slice, two commits; 2 total stored.

1. **Size.** *Recommended:* one slice and two commits: first `byte_size` and `chunk_records` with
   their unit tests (about 40 lines of code and 90 of tests, pure), then `run_import`, the fixture
   and the integration tests. The alternative is two slices, which means two merges for code
   that is only useful together. Accept about 440 lines?
2. **`on_chunk` argument.** `stored` counts every record of the batch stored so far, resumed ones
   included (so progress doesn't restart at 0 after a retry). The alternative is the number
   handled in this run. *Recommended:* total stored.

## Done when
- `ruff format`, `ruff check`, `mypy` and the full suite pass.
- `grep -rn "update(\|UPDATE\|delete(" backend/app/services backend/app/repositories` still
  finds only the statement in `repositories/import_batches.py` (and the word in comments).
- Mutation checks fail the relevant tests: remove the project lock, remove the `done` skip, and
  open `on_chunk` outside the chunk's transaction.
- The roadmap and umbrella plan are updated.
- Works in the local Docker stack: no migration, the stack is healthy.
