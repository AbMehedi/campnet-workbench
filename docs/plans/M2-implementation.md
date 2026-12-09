# M2 — Ingestion and media: implementation plan
Roadmap: M2 (M2-00 … M2-07b, CP-1) · Status: approved · Date: 2026-11-24
Author: planning session with the maintainer. **Implementer:** read this whole file, `AGENTS.md`,
`docs/plans/ROADMAP.md`, and plans 0003/0004 (conventions) before writing any code.

---

## 1. Goal and non-goals

### Goal
A curator can import an Apify **Facebook posts scraper** export (JSON array or JSONL) into a
project. The system:
- stores the exact uploaded file in private storage, with its SHA-256;
- keeps one immutable `raw_records` row per record, holding the parsed payload, the record's
  position in the file, a hash, the outcome and the issues found;
- normalizes each valid record into a `posts` row;
- rejects malformed records with stable reason codes and never silently drops them;
- skips records already imported (`skip_existing`), so re-importing the same export creates no
  duplicate posts;
- runs the work as a tracked, idempotent, crash-recoverable background job, with status and a
  validation report over HTTP.

Media references in records are registered as `media_assets` linked to posts in order, and image
files can be attached to them, validated, from private storage.

**Exit criterion (design §17):** the synthetic export can be imported repeatedly without
unintended duplicates or loss of the original payload. The maintainer verifies this in CP-1.

### Non-goals (explicitly out of scope for M2)
- **Authentication and authorization (M4-01/M4-02).** M2 HTTP routes are mounted **only** when
  `APP_ENV` is `development` or `test`, behind a `current_actor` placeholder dependency.
- **APIs:** no project, user or data-source HTTP API. Projects and data sources are created with
  the dev CLI.
- **Frontend:** no work in M2.
- **Storage backends:** no S3-compatible adapter. Only the interface and the local filesystem
  adapter.
- **Media:**
  - No downloading of media from source URLs. That becomes a later slice, M2-08, after a policy
    ADR covering platform terms, a host allowlist and SSRF.
  - No media serving, thumbnails or viewer (M4-06).
  - No byte-level media deduplication.
- **Text:**
  - No OCR. The scraper's `media[].ocrText` is the platform's generated image description; it is
    stored as source metadata and **never** treated as OCR output.
  - No text normalization (NFC) and no `text_revisions` (M3-04). `posts.text_original` is
    stored exactly as received.
- **Import behaviour:**
  - No duplicate policy other than `skip_existing`.
  - No fingerprint deduplication for records without a source ID (they are rejected).
  - No other Apify actors or platforms.
- **Out for M2, planned in M5:** no pseudonymization of author IDs (M5 export), no audit events
  (M5-02), no git-commit provenance (M5-03).
- **Operations:**
  - No manual post creation.
  - No retry or cancel endpoint for failed jobs.
  - No job list UI.
  - No deletion or retention process.
  - No upload rate limiting.
  - No malware scanning.
  - No Compose healthchecks.

---

## 2. Decisions made (maintainer, 2026-11-24)

| # | Decision | Rationale |
|---|---|---|
| D1 | M2 import/media routes exist only in `development`/`test` (production: not mounted → 404), behind `get_current_actor` placeholder returning an anonymous dev actor; `*_by_user_id` columns nullable. Dev CLI creates projects/data sources. | Keeps CP-1 runnable through `/api/docs` without shipping an unauthenticated endpoint; M4-02 swaps one dependency. |
| D2 | First adapter: Apify **Facebook posts scraper** (`apify/facebook-posts-scraper`) as `apify.facebook_posts` v1, behind an adapter registry. A record without `postId` is rejected. | Explicit, testable mapping; more actors become new adapters. |
| D3 | Raw preservation = byte-exact original file in private storage (+ SHA-256 on `import_batches`) **and** per-record parsed `jsonb` + locator + hash in `raw_records`. Records `jsonb` can't hold (`\u0000`, lone surrogates) are kept with `payload NULL` and a rejection issue. Consequence: storage (M2-06) is built before the import job/API. | JSONB reorders keys, drops duplicate keys and rejects NUL; the file is the exact record of what was received. One-way door, so keep everything. |
| D4 | Post identity = unique `(project_id, source_platform, source_record_id)`. Every record of every batch gets its own immutable `raw_records` row (outcome `accepted`/`duplicate`/`rejected`, decided before insert). `content_changed` flags duplicates whose normalized content differs. Retrying the same batch is idempotent via unique `(import_batch_id, record_index)`. Only `skip_existing`. | Same post collected twice is one post; every received record stays traceable. |
| D5 | Media: register references from records (`file_status = pending`), attach local files via a dev-only API endpoint and a CLI bulk command. URL download deferred (new roadmap item M2-08 after a policy ADR). | Works for synthetic images, needs no outbound network, avoids SSRF/platform-terms decisions now. |
| D6 | Generic `processing_jobs` table (typed target FK, guarded state transitions, `heartbeat_at`, attempts). Stale `running` jobs → `WORKER_LOST`, re-queued up to `max_attempts = 3` by a sweep at worker startup, at import creation, and lazily on the status endpoint. | Reused by OCR (M3) and export (M5); imports are idempotent so automatic retry is safe. |
| D7 | Collation ADR: new identifier/key text columns use `COLLATE "C"`; database default collation unchanged; Bangla-aware display sorting uses ICU explicitly at query time later (M4+). | Byte-order keys are immune to glibc-upgrade index corruption; no DB volume rebuild. |
| D8 | `posts.author_ref` = platform author ID as received (`user.id`); pseudonymization decided at export (M5). Recorded in an ADR. | Raw payload contains it anyway; decide pseudonymization where data leaves the system. |
| P1 | This one document is the plan for every M2 slice (no separate `NNNN-*.md` files). Each step = one roadmap slice = one branch `feat/M2-xx-<slug>` from up-to-date `main`. The implementer **stops for maintainer code review before every commit** and **never pushes** or opens PRs without explicit permission. | Matches AGENTS.md rules 2, 3, 7 and the maintainer's standing preferences. |

### Implementation-level defaults (proposed to the maintainer during planning, not vetoed; deviate only with approval)
- **Text:**
  - Text is stored exactly as received.
  - `posts.text_original` is nullable: `NULL` means the record had no `text` field, `''` means
    the text was empty.
- **Timestamps:**
  - `time` (ISO 8601 with offset or `Z`) is converted to UTC.
  - If `time` is absent, invalid, out of range or naive, a valid `timestamp` (epoch **seconds**)
    is used, as UTC; when both are valid and differ by more than 1 s, `time` wins with a
    `timestamp_mismatch` warning (step 4 table).
  - A naive `time` gives the warning `naive_timestamp` and is not used: `published_at` falls back
    to a valid `timestamp`, else `NULL` (step 4 table).
  - The original values are always kept in `source_metadata`.
- **Files and parsing:**
  - Files must be UTF-8; a UTF-8 BOM is tolerated.
  - JSON arrays are split into elements by a byte scanner and JSONL by lines; both decode each
    record with the same strict `json.loads` (see the step 3 "As built" note).
  - A record over **1 MiB** (its bytes as written) is rejected, in both formats.
  - At most **100 000** records per import.
  - `NaN`/`Infinity` are rejected as invalid JSON.
- **Upload:** `multipart/form-data`. The size limit is `MAX_UPLOAD_BYTES`; a `Content-Length`
  guard rejects oversize requests before the body is parsed.
- **Writes:** the import job commits in chunks of **500** records, under a per-project Postgres
  advisory lock, and resumes after a crash by skipping record indexes that already exist.
- **Storage:**
  - Keys are internal: `imports/<32 hex>` and `media/<32 hex>`.
  - Writes are atomic and never overwrite.
  - Stored objects are never deleted.
- **Media validation:**
  - Allowlist: JPEG, PNG, WebP, GIF.
  - The type is detected from magic bytes; extensions and client MIME types are ignored.
  - Pillow reads the dimensions, with `MAX_IMAGE_PIXELS` capped.
- **Media identity:**
  - Media assets are deduplicated by `(project_id, source_platform, source_media_id)` only, never
    by file bytes. The same image across posts is a research observation, not something to merge.
  - `post_media` keeps the original position in the record's `media` array. Gaps are allowed
    where a media item was skipped.
- **Provenance:** `import_batches` records the adapter ID, the adapter version and the app version
  (`0.1.0` from the package). The git commit comes in M5-03.
- **New error codes:** `CONFLICT` (409), `PAYLOAD_TOO_LARGE` (413),
  `UNSUPPORTED_MEDIA_TYPE` (415), `LENGTH_REQUIRED` (411), `SERVICE_UNAVAILABLE` (503).
- **Job timeouts:**
  - RQ `job_timeout`: import 30 min.
  - Heartbeat stale after 5 min.
  - Re-enqueue a `queued` job not started after 10 min.
- **Immutability in the database:** `raw_records` gets a trigger that rejects `UPDATE` and
  `DELETE`. Rule 4 is then enforced by PostgreSQL, not just by convention.

---

## 3. Architecture / approach summary

```
                    (dev/test only)                                  (worker container, queue "default")
POST /projects/{id}/imports ──► storage.put(imports/<key>) ──► import_batches + processing_jobs(queued) ──► enqueue(run_processing_job)
        │  stream+hash+size-limit                                   commit, then enqueue                         │
        │                                                                                                         ▼
GET /imports/{id}  ◄── processing_jobs status/progress (lazy stale check)          guarded start: queued→running (attempts+1)
GET /imports/{id}/records ◄── raw_records (outcome, issues; never payload)         verify file sha256 → parse (scanner/JSONL)
GET /jobs/{id}                                                                     → adapter.normalize(record) → NormalizedRecord
                                                                                   → chunk(500): advisory lock; existing keys;
                                                                                     INSERT raw_records (+outcome) → posts → media
                                                                                     → progress + heartbeat_at (same txn) → commit
                                                                                   → finalize counts → succeeded
```

Layering (AGENTS.md): `api/v1` (HTTP only) → `schemas` (pydantic I/O) → `services` (rules,
transactions) → `repositories` (queries) → `models`. Pure, I/O-free logic (parsing, mapping,
validation) lives in `app/ingestion/` and is unit-tested without Docker. Storage is a Protocol in
`app/storage/`. Jobs live in `app/processing/`.

New packages/modules (created only in the step that needs them):
```
backend/app/
  ingestion/{__init__,issues,parsers}.py
  ingestion/adapters/{__init__,base,apify_facebook_posts}.py # registry, types, first adapter
  storage/{__init__,base,local}.py
  models/{source,imports,post,job,media}.py
  repositories/{__init__,posts,raw_records,jobs,media}.py
  services/{__init__,projects,data_sources,imports,jobs,media}.py
  processing/{jobs,import_job}.py
  schemas/{__init__,imports,jobs,media}.py
  api/v1/{imports,jobs,media}.py
  devtools/{__init__,synthetic_apify}.py
  cli.py
backend/tests/fixtures/apify/*.json[l]
docs/architecture/decisions/0005-text-collation.md
docs/architecture/decisions/0006-ingestion-provenance-and-duplicates.md
docs/testing/CP-1-import.md
```

---

## 4. Ordered implementation steps

Every step:
- **Start:** branch from up-to-date `main` as `feat/<roadmap-id>-<slug>`.
- **Write tests first** where practical.
- **Before stopping for review, run:**
  `cd backend && uv run ruff format . && uv run ruff check . && uv run mypy && uv run pytest -q`,
  plus the integration suite (`docker compose --profile test run --rm backend-test`, or a host
  run per `backend/tests/integration/README.md`). If Docker isn't available, say so; never
  claim a skipped suite passed.
- **Size:** at most ~400 changed lines, not counting lockfiles and fixtures. If a step grows
  beyond that, split it and tell the maintainer.
- **Stop:** show the diff summary and test output, then **wait for the maintainer's review
  before committing**.
- **Commit message:** imperative summary, then why, then a reference to
  `docs/plans/M2-implementation.md §4 step N`. No `Co-Authored-By` trailer.
- **After the commit:** tick the roadmap item and ask before any push.

### Step 0 — Prerequisites (no application code)
- The maintainer merges `feat/M1-06-secret-key-guard` into `main`. M2 must build on ADR 0004 and
  `load_settings_or_exit()`.
- Commit this file, plus a `docs/plans/ROADMAP.md` edit that replaces the M2 section with the
  order below and adds the deferred item M2-08:
  ```
  - [ ] M2-00 ADRs: text collation (0005); ingestion provenance, duplicates, dev-only import API, author refs (0006)
  - [ ] M2-01 `data_sources`, `import_batches`, `raw_records` models + migration (raw_records append-only trigger)
  - [ ] M2-02 Streaming JSON/JSONL parser + record issue codes (pure, synthetic fixtures)
  - [ ] M2-03 `posts` model + migration; adapter registry; `apify.facebook_posts` v1 normalizer
  - [x] M2-04a Import chunk (plan: M2-04a-import-chunk.md)
  - [x] M2-04b Finalize batch (plan: M2-04b-finalize-batch.md)
  - [x] M2-04c Import run: run_import, chunker, retry, concurrency (plan: M2-04c-run-import.md)
  - [x] M2-04d Synthetic fixtures + end-to-end import test (plan: M2-04d-fixtures.md)
  - [x] M2-04e Dev services (create project / data source) (plan: M2-04e-dev-services.md)
  - [x] M2-04e2 Dev CLI (plan: M2-04e2-dev-cli.md)
  - [ ] M2-04f Seeded demo dataset generator (JSONL only)
  - [x] M2-06 Storage interface + local filesystem adapter (moved before M2-05: the worker reads uploads)
  - [ ] M2-05a `processing_jobs` + import job + stale-job recovery (found in M1-05)
  - [ ] M2-05b Import HTTP API (dev/test only): upload → batch → job; status, report, job endpoints
  - [ ] CP-1 Curator checkpoint (script in docs/testing/CP-1-import.md)
  - [ ] M2-07a `media_assets` + `post_media` (ordering) + registration during import
  - [ ] M2-07b Attach media files (dev-only API + CLI bulk attach) with MIME/size/dimension validation
  - [ ] M2-08 Media download job — moved after M2-07a on 2026-12-10; policy in ADR 0008
  ```
- Acceptance: `git log main` contains the M1-06 merge; roadmap renders with the list above.

### Step 1 — M2-00 ADRs (docs only)
Files: `docs/architecture/decisions/0005-text-collation.md`,
`docs/architecture/decisions/0006-ingestion-provenance-and-duplicates.md` (ADR format of 0004).
- **0005 (collation):**
  - **Facts first:** record what the Compose DB actually uses:
    `docker compose exec db psql -U campnet -d campnet -c "SELECT datcollate, datctype, datlocprovider FROM pg_database WHERE datname = current_database()"`.
    Expected: libc `en_US.utf8`. Record whatever it is.
  - **The point:** under a deterministic collation, equality and uniqueness are byte-wise already.
    The risks are sort order, and btree indexes on text going corrupt when glibc changes its
    collation rules.
  - **Decision:**
    - Identifier and key columns use `COLLATE "C"`: source IDs, platform and adapter
      identifiers, storage keys, hashes, author refs.
    - Human-text columns keep the database default.
    - Language-aware sorting (Bangla) will use explicit ICU collations at query time when a UI
      needs it (M4+).
    - Existing `projects.slug` (ASCII) and `lower(users.email)` are left unchanged and documented.
    - After OS or glibc upgrades, check `pg_database.datcollversion` / `REINDEX` (PG 18 warns on a
      version mismatch).
- **0006 (ingestion):** record D1, D3, D4, D5, D6, D8 from §2 with their consequences:
  - the import API is dev/test only until M4-02;
  - the original file plus `jsonb` is the definition of "raw preserved";
  - the post identity key; the duplicate and `content_changed` semantics;
  - media is attach-only and download is deferred;
  - `author_ref` is raw until the M5 export decision;
  - `media[].ocrText` is not OCR.
- Acceptance: both ADRs are present with `Status: Accepted`, and `0005` contains the observed
  collation query output.

### Step 2 — M2-01 `data_sources`, `import_batches`, `raw_records`
Files:
- `backend/app/models/source.py` (`DataSource`)
- `backend/app/models/imports.py` (`ImportBatch`, `RawRecord`, the `ImportFormat`,
  `DuplicatePolicy` and `RecordOutcome` StrEnums)
- `backend/app/models/__init__.py` (export them)
- the migration `backend/migrations/versions/<rev>_data_sources_import_batches_raw_records.py`
- `backend/tests/integration/test_import_models.py`
- `backend/tests/unit/test_models.py` (enum sets)

Use the helpers in `app/models/mixins.py`: `uuid_pk`, `created_at_column`, `updated_at_column`,
`not_blank`, `one_of`. Define relationships with `lazy="raise"`.

`data_sources`

| column | type | notes |
|---|---|---|
| id | uuid PK | |
| project_id | uuid NOT NULL FK projects RESTRICT | |
| name | varchar(200) NOT NULL | `ck_data_sources_name_not_blank`; unique `uq_data_sources_project_name` (project_id, name) |
| description | text NOT NULL default `''` | |
| source_platform | varchar(32) COLLATE "C" NOT NULL | `ck_data_sources_platform_format`: `^[a-z0-9_]+$` |
| adapter | varchar(64) COLLATE "C" NOT NULL | `ck_data_sources_adapter_format`: `^[a-z0-9_]+(\.[a-z0-9_]+)*$`; must exist in the registry (service check, step 6) |
| created_at, updated_at | timestamptz | |

`import_batches`

| column | type | notes |
|---|---|---|
| id | uuid PK | |
| project_id | uuid NOT NULL FK projects RESTRICT | index `(project_id, id)` for newest-first listing |
| data_source_id | uuid NOT NULL FK data_sources RESTRICT | |
| uploaded_by_user_id | uuid NULL FK users RESTRICT | NULL until auth (M4) |
| format | varchar(8) NOT NULL | `ck_…_format` in (`json`,`jsonl`) |
| adapter | varchar(64) COLLATE "C" NOT NULL | copied from the data source at creation |
| adapter_version | integer NOT NULL | `> 0` |
| app_version | varchar(64) NOT NULL | |
| language_tag | varchar(35) NOT NULL | not blank |
| duplicate_policy | varchar(32) NOT NULL default `skip_existing` | CHECK in (`skip_existing`) |
| original_filename | varchar(255) NOT NULL default `''` | sanitized display value only; never used in paths or logs |
| file_storage_key | varchar(128) COLLATE "C" NOT NULL | unique `uq_import_batches_file_storage_key`; `^imports/[0-9a-f]{32}$` |
| file_sha256 | char(64) COLLATE "C" NOT NULL | `^[0-9a-f]{64}$`; index `(project_id, file_sha256)` |
| file_byte_size | bigint NOT NULL | `>= 0` |
| records_total, records_accepted, records_duplicate, records_rejected | integer NULL | set once, when the job finishes |
| issue_counts | jsonb NULL | `{code: count}`, set once, when the job finishes |
| completed_at | timestamptz NULL | |
| created_at | timestamptz | |

`raw_records` (append-only)

| column | type | notes |
|---|---|---|
| id | uuid PK | |
| import_batch_id | uuid NOT NULL FK import_batches RESTRICT | unique `uq_raw_records_batch_index` (import_batch_id, record_index) |
| record_index | integer NOT NULL | `>= 0`: 0-based position among records (JSON array element / non-blank JSONL line) |
| line_number | integer NULL | 1-based physical line (JSONL only) |
| payload | jsonb NULL | NULL only when the record could not be parsed or stored |
| payload_sha256 | char(64) COLLATE "C" NULL | SHA-256 of canonical JSON (`json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)`, UTF-8) |
| content_sha256 | char(64) COLLATE "C" NULL | adapter's normalized-content fingerprint (step 4); NULL for rejected |
| source_record_id | varchar(256) COLLATE "C" NULL | extracted when possible (for the report) |
| outcome | varchar(16) NOT NULL | CHECK in (`accepted`,`duplicate`,`rejected`) |
| issues | jsonb NOT NULL default `'[]'` | list of `{"code","field","severity"}`; never values |
| content_changed | boolean NULL | non-NULL only for `duplicate` |
| created_at | timestamptz | |

CHECKs on `raw_records`:
- `(outcome = 'duplicate') = (content_changed IS NOT NULL)`;
- `outcome <> 'rejected' OR jsonb_array_length(issues) > 0` (written as a `CASE`, so a non-array
  `issues` value can't make it raise);
- `outcome = 'rejected' OR payload IS NOT NULL`.

**Added during the step 2 review (2026-11-24), as built:**
- **`raw_records.project_id`** (uuid NOT NULL) has a composite FK
  `fk_raw_records_import_batch_project` on (import_batch_id, project_id) →
  `import_batches(id, project_id)`, which replaces the single-column batch FK. There are also
  `uq_raw_records_id_project` and `uq_import_batches_id_project`, so posts and processing jobs can
  use the same pattern.
- **`import_batches`** has a composite FK `fk_import_batches_data_source_project` on
  (data_source_id, project_id) → `data_sources(id, project_id)`, via `uq_data_sources_id_project`.
- **New CHECKs:**
  - `ck_import_batches_results_all_or_none`: `completed_at`, `records_*` and `issue_counts` are
    all NULL or all set;
  - `ck_import_batches_record_counts`: the counts are non-negative and add up;
  - `ck_import_batches_issue_counts_object`;
  - `ck_raw_records_kept_has_identity`: accepted and duplicate records have
    `source_record_id` and `content_sha256`;
  - `ck_raw_records_rejected_has_no_content`.
- **Nullable JSONB** columns use `JSONB(none_as_null=True)`.
- **The trigger message** is `"<TG_OP> on append-only table raw_records"`.

Migration (autogenerate, then hand-edit):
- **CHECK literals:** write them out in the migration; never import from `app`.
- **Names:** every constraint gets an explicit name of at most 63 characters.
- **Collation:** `sa.String(…, collation="C")` for the "C" columns.
- **Append-only trigger:** add it with `op.execute`:
  ```sql
  CREATE FUNCTION campnet_reject_modification() RETURNS trigger LANGUAGE plpgsql AS
  $$ BEGIN RAISE EXCEPTION 'append-only table: %', TG_TABLE_NAME USING ERRCODE = '55000'; END $$;
  CREATE TRIGGER raw_records_append_only BEFORE UPDATE OR DELETE ON raw_records
  FOR EACH ROW EXECUTE FUNCTION campnet_reject_modification();
  ```
- **Downgrade:** drop the trigger and the function before the tables, and drop tables in
  reverse dependency order.

Tests (integration, using the `db_session` + `begin_nested()` pattern from
`test_identity_models.py`; assert SQLSTATE **and** constraint name):
- **Constraints:** every CHECK/unique/FK above rejects bad values.
- **Enum guard:** parametrized inserts of every enum value. Alembic doesn't compare CHECKs.
- **Immutability:**
  - `UPDATE raw_records …` fails with SQLSTATE `55000`, and so does `DELETE`;
  - `TRUNCATE` still works (the test teardown relies on it later).
- **jsonb behaviour:** a Bangla/emoji/ZWJ/ZWNJ payload round-trips equal; a payload containing
  `"\u0000"` is rejected by PostgreSQL. This documents why the parser must catch it.
- **Collation:** `information_schema.columns.collation_name = 'C'` for every "C" column.
- **Drift:** `test_migrations.py` stays green. If Alembic reports a spurious collation diff, fix
  the model/migration so the two match; don't weaken the test.

Acceptance: `uv run alembic upgrade head && uv run alembic downgrade base && uv run alembic upgrade head`
works on the dev DB; the full test suite passes.

### Step 3 — M2-02 Streaming parser + issue codes (pure)
Files:
- `backend/app/ingestion/__init__.py`
- `backend/app/ingestion/issues.py`
- `backend/app/ingestion/parsers.py`
- (as built: no new dependency; see the "As built" note below)
- `uv.lock`
- `backend/tests/unit/test_parsers.py`

`issues.py`:
- `class Severity(StrEnum)` with `ERROR = "error"` and `WARNING = "warning"`.
- `class IssueCode(StrEnum)`, with these stable snake_case values:
  - parser: `invalid_json`, `invalid_utf8`, `record_too_large`, `not_an_object`,
    `unsupported_null_character`, `invalid_unicode`;
  - adapter: `missing_field`, `invalid_type`, `blank_value`, `value_too_long`,
    `invalid_timestamp`, `naive_timestamp`, `missing_timestamp`, `timestamp_mismatch`,
    `invalid_url`, `missing_author`, `unsupported_media_type`.
- `@dataclass(frozen=True) class Issue` with fields `code`, `severity` and `field: str | None`,
  plus `to_json()`.
- `class ImportFileError(Exception)` carries `code: FileErrorCode`, a StrEnum with the values
  `INVALID_ENCODING`, `INVALID_JSON`, `NOT_A_JSON_ARRAY`, `TOO_MANY_RECORDS`,
  `FILE_INTEGRITY_ERROR` and `ADAPTER_UNAVAILABLE`. These are whole-file failures, so the job fails.

`parsers.py`:
- `@dataclass(frozen=True) class ParsedRecord` with fields `index: int`,
  `line_number: int | None`, `payload: dict[str, object] | None` and `issue: Issue | None`.
- `validate_json_array(stream: BinaryIO) -> int` is the pre-pass. It scans the whole file and
  requires the top-level value to be an array. It returns the element count and
  raises `ImportFileError` for a UTF-16/32 file, invalid JSON grammar, a non-array top level, or more than
  `MAX_RECORDS_PER_IMPORT = 100_000` elements.
- `count_jsonl_records(stream) -> int` is the pre-pass for JSONL: it counts the non-blank lines.
- `iter_records(stream: BinaryIO, fmt: ImportFormat) -> Iterator[ParsedRecord]` yields records in
  file order.
  - **JSON:** split the array into elements with the byte scanner (as built).
  - **JSONL:**
    - Split lines from chunked reads (as built; no `readline`). A line over
      `MAX_RECORD_BYTES = 1 << 20` is skipped to its end and yields `record_too_large`.
    - Skip blank lines, but still count them in `line_number`.
    - Decode as UTF-8 (an `invalid_utf8` record on failure).
    - Parse with `json.loads(…, parse_constant=_reject)`, so `NaN`/`Infinity` give
      `invalid_json`.
  - **Both formats:**
    - Strip a UTF-8 BOM at the start of the file.
    - A payload that isn't a JSON object yields `not_an_object`.
    - After parsing, `find_unstorable_text(obj)` walks keys and values recursively. Any `"\x00"`
      yields `unsupported_null_character`; any character in U+D800–U+DFFF yields
      `invalid_unicode`. In both cases `payload` is set to `None`.
- `canonical_json_sha256(obj) -> str` (spec in the step 2 table).
- Both formats decode records with the same function, so hashes match across formats.

Tests (unit, synthetic bytes inline; no files needed):
- JSON and JSONL give identical `ParsedRecord` payloads and hashes for the same records.
- A BOM is tolerated.
- Blank JSONL lines are skipped but `line_number` stays correct.
- Each issue code is produced by a minimal input.
- An oversize line is rejected and parsing continues with the next line.
- `NaN` is rejected.
- `\u0000`, `\ud800` and a NUL inside a key are rejected.
- Bangla with combining marks, ZWJ (U+200D), ZWNJ (U+200C), emoji and mixed script survives
  byte-for-byte.
- The pre-pass raises the correct `FileErrorCode` for invalid UTF-8, a truncated array, a
  top-level object, and 100 001 elements (generate a small `[{},{},…]` in memory).
- Streaming: a 20k-record generated JSONL is parsed without reading it all into memory.
  Assert that `iter_records` is lazy, e.g. by consuming the first item from an infinite generator
  stream.

Acceptance: `uv run pytest -q tests/unit/test_parsers.py` passes; mypy strict is clean.
**As built (2026-11-24): no ijson.** Two review rounds found that neither ijson backend is
safe for raw evidence:
- the C backend (yajl2_c) silently turns a lone `"\ud800"` into `"?"`, and fails on integers
  above 2^63;
- the pure-Python backend accepts non-JSON (`+1`, `.5`, `1.e5`, NBSP between tokens, `-1e400`
  as `-inf`), and turns a bare Bangla digit `৫` into the integer 5;
- `parse`/`items` use memory per nesting level: a 200 KB, depth-100 000 file needed GBs.

So `parsers.py` uses its own byte scanner for JSON arrays. It finds each top-level element's
boundaries by tracking strings, escapes and depth with an integer. JSON arrays and JSONL lines
then decode each record with the **same** strict `json.loads`. Consequences, all tested:
- **Same decoding in both formats:** the same payloads, hashes, issue codes and 1 MiB record
  limit. The one difference is how grammar errors are handled (next point).
- **In JSON arrays, a grammar error fails the whole file** (`INVALID_JSON`), as originally
  planned. A stray quote or a missing comma can move element boundaries and merge neighbouring
  records into one rejected record (found in the second review). Problems that can't move a
  boundary stay per-record: `invalid_utf8`, `record_too_large`, `nesting_too_deep`, non-finite
  numbers and over-long integers (`invalid_json`), `not_an_object`, NUL and surrogates. In
  JSONL every problem is per-record, because line boundaries never depend on content. The JSON
  pre-pass therefore decodes every element (about +1.4 s per 37 MB).
- **Size limit:** it applies to a record's bytes as written, including indentation inside
  pretty-printed elements.
- **Locators:** a rejected array element is located by its `record_index` (the element position
  in the stored file); `line_number` stays JSONL-only.
- **Whole-file failures** are UTF-16/32 (`INVALID_ENCODING`), not an array
  (`NOT_A_JSON_ARRAY`), broken array structure such as an unterminated array, an empty element,
  a trailing comma or content after `]` (`INVALID_JSON`), and too many records.
- **A new issue code, `nesting_too_deep`,** applies above `MAX_NESTING_DEPTH = 512`. It is
  checked on the raw bytes before `json.loads`.
- **Bounded memory** of about 2 MiB per element, whatever the depth. Throughput is about
  26 MB/s on JSON arrays.
- **`payload_sha256` comes from the parsed value.** The jsonb copy may print some numbers
  differently (`-0.0` becomes `0.0`; large floats come back as integers), so step 5 must compare
  stored payloads with that in mind. The original file stays the authority.
- **No dependency changes** in this step.

### Step 4 — M2-03a/M2-03b `posts`, adapter registry, `apify.facebook_posts` v1

**Decided with the maintainer (2026-11-24), after re-reading the actor README:**
- **Split:** M2-03a (registry + adapter; pure, unit tests, no migration) is built first, then
  M2-03b (`posts` model + migration). Two branches, two reviews.
  Estimated size: 03a ≈ 330 code + ≈ 400 test lines; 03b ≈ 200 code + ≈ 300 test lines.
  **Size exception (approved with this plan):** the §4 ~400-line rule counts tests, so both
  slices are accepted above it at these estimates. If 03a goes past ~800 changed lines, stop and
  propose moving the media mapping to its own slice.
- **Fingerprint without URLs.** README photo URLs (`photo_image.uri`, `thumbnail`) are signed
  CDN URLs with `oh=`/`oe=` (expiry) parameters and change between scrapes. Post URLs aren't
  content. `content_sha256` = text + `published_at` + media references `[position, __typename, id]`.
  ADR 0006 §3 is amended in 03a.
- **`author_ref` = `user.id` only.** `facebookId` is not documented in the README; it equals
  `user.id` in page-authored examples but may be the page for other posts. No fallback;
  `facebookId` is kept in `source_metadata.facebook_id`. ADR 0006 §9 is amended in 03a.
- **Posts are append-only in M2**, enforced by a trigger like `raw_records`. No `updated_at`
  until a slice makes posts mutable (e.g. curator-confirmed language).
- **The adapter is pure:** no clock, no I/O, deterministic. The same payload always gives an equal
  `NormalizedRecord`, so a post and its fingerprint can be re-derived from the parsed original
  file forever (not from the stored `jsonb`, whose numbers can change type; step 3 note).
- **The D4 key's platform is DB-enforced:** posts reference the data source through
  `(data_source_id, project_id, source_platform)`.

#### Step 4a — M2-03a Adapter registry + `apify.facebook_posts` v1 (pure)
Branch `feat/M2-03a-apify-adapter`.

Files:
- `backend/app/ingestion/issues.py`: add `DUPLICATE_MEDIA_ID = "duplicate_media_id"` to the
  adapter codes (codes are only ever added).
- `backend/app/ingestion/adapters/base.py`: the types, the `SourceAdapter` Protocol and
  `UnknownAdapterError` (no imports from the other adapter modules, so there is no import cycle).
- `backend/app/ingestion/adapters/__init__.py`: the registry (`build_registry`, `ADAPTERS`,
  `get_adapter`); re-exports the public names from `base`.
- `backend/app/ingestion/adapters/apify_facebook_posts.py`: the v1 adapter (imports `base`).
- `backend/tests/unit/test_adapter_registry.py`
- `backend/tests/unit/test_adapter_apify_facebook_posts.py`
- `docs/architecture/decisions/0006-ingestion-provenance-and-duplicates.md`: amend
  - §3: the fingerprint covers text, publication time and media references (position, type,
    source media ID); it excludes engagement counts and **all URLs**, because signed CDN URLs
    change between scrapes;
  - §9: `author_ref` is `user.id` as received, with no fallback to `facebookId`;
  - add an "Amended: <date>, M2-03a" line under Status.
- `docs/plans/ROADMAP.md`: tick M2-03a.

No database access, no migration. The adapter modules import nothing from `app.models` or
`app.db` themselves (tests may import `app.models.source` for the pattern constants;
`app.ingestion.parsers`, which provides `canonical_json_sha256`, already imports
`app.models.imports` for `ImportFormat`, and that's fine).

**Types (`adapters/base.py`)** — all dataclasses `frozen=True, slots=True`:
- `MediaRef`: `position: int`, `source_media_id: str | None`, `source_url: str | None`,
  `media_type: Literal["image"]`, `declared_width: int | None`, `declared_height: int | None`,
  `source_metadata: dict[str, object]`.
- `NormalizedPost`: `source_url: str | None`, `published_at: datetime | None` (tz-aware UTC),
  `text_original: str | None`, `author_ref: str | None`, `source_metadata: dict[str, object]`.
  `language_tag`, `project_id`, `data_source_id`, `raw_record_id` and `source_platform` are not
  here: step 5 takes them from the batch and the adapter.
- `NormalizedRecord`: `source_record_id: str | None`, `post: NormalizedPost | None`,
  `media: tuple[MediaRef, ...]`, `issues: tuple[Issue, ...]`, `content_sha256: str | None`.
  Invariants, checked in `__post_init__` (raise `ValueError` with a **fixed message**; never
  interpolate `self` or any field value). Together they guarantee the `raw_records` CHECKs
  `kept_has_identity` and `rejected_has_no_content`:
  - `post is None` ⇔ some issue has `Severity.ERROR` ⇔ `content_sha256 is None`;
  - `post is None` ⇒ `media == ()`;
  - `post is not None` ⇒ `source_record_id is not None`;
  - `content_sha256`, when set, fullmatches `[0-9a-f]{64}`;
  - `source_record_id`, when set, is not blank and is at most 256 code points;
  - `post.published_at`, when set, is tz-aware with `utcoffset() == timedelta(0)`.
  - `source_record_id` is set whenever `postId` is valid, even if the record is rejected for
    another reason (the report shows it; `raw_records.source_record_id` is nullable).
- **Rule 6, no content in reprs:** declare `text_original`, `author_ref`, `source_url` and
  `source_metadata` (on `NormalizedPost` and `MediaRef`) with `field(repr=False)`, so a logged
  object or a `%r` never carries post content.
- `class SourceAdapter(Protocol)`: read-only properties `adapter_id: str`, `version: int`,
  `source_platform: str`; method `normalize(self, payload: Mapping[str, object]) -> NormalizedRecord`.
  The v1 class satisfies it with plain attributes (a test assigns an instance to a
  `SourceAdapter`-typed variable so mypy checks conformance).
- `class UnknownAdapterError(KeyError)`; its message names only the requested adapter ID and
  version (never record data).
- Registry (`adapters/__init__.py`): `build_registry(adapters: Iterable[SourceAdapter]) ->
  Mapping[tuple[str, int], SourceAdapter]` raises `ValueError` on a duplicate
  `(adapter_id, version)`; `ADAPTERS = build_registry((ApifyFacebookPostsV1(),))`, so a duplicate
  fails at import time.
- `get_adapter(adapter_id: str, version: int | None = None) -> SourceAdapter`: `None` = the
  highest registered version of that ID; unknown ID or version → `UnknownAdapterError`.

**`apify.facebook_posts` v1** (`adapter_id="apify.facebook_posts"`, `version=1`,
`source_platform="facebook"`). Field names from the actor's public README example, checked
2026-11-24; unknown fields stay only in `raw_records.payload`.

General rules:
- **JSON `null` counts as absent** for every field below (the value is still in the raw payload).
- **No coercion.** Strings must be `str`; integers are `type(x) is int` (so `bool` is rejected);
  floats are accepted only for `timestamp`. Numeric IDs are not turned into strings.
- **Blank** means `not value.strip()`. **Length** limits count code points (as `varchar` does).
- **Severity:** only `postId` problems and a non-string `text` are errors (record rejected).
  Every other problem is a warning; the value becomes `None` or the media item is skipped.
- **Issue `field`** is a path such as `postId`, `user.id`, `media[2].photo_image.width`; it never
  contains a value (rule 6).
- **Every row is always evaluated**, whatever earlier rows found: a rejected record reports every
  issue, errors and warnings, so step 5 stores the full list.
- **Issue order** follows the table order (postId, text, url, time/timestamp, user, media in
  index order), so tests can compare tuples. Within the `published_at` row: the `time` issue,
  then the `timestamp` issue, then `timestamp_mismatch` or `missing_timestamp`.
- **Regexes** are applied with `re.fullmatch` (never `re.match` with `$`, which in Python also
  matches before a trailing `\n`).
- **Valid URL:** a `str` in which no character is whitespace (`ch.isspace()`) or in a Unicode
  category starting with `C` (`unicodedata.category`), so NBSP, U+0085 and U+2028 are rejected.
  Known consequence: this also rejects ZWJ/ZWNJ (category Cf) and private-use characters, so a
  Bangla IRI containing ZWNJ becomes `invalid_url` (a warning; the raw payload keeps the value);
  `urlsplit` scheme `http` or `https` (case-insensitive); a non-empty `hostname`. `urlsplit`
  raising `ValueError` = invalid.
- **Timestamp range** R = [2004-01-01T00:00:00Z, 2100-01-01T00:00:00Z). Fixed, no clock. The
  check applies to the UTC instant; a naive value is compared with R's bounds with `tzinfo`
  dropped.
- **Strict `time` grammar.** `datetime.fromisoformat` accepts far more than ISO 8601 (any
  one-character separator, basic format, week dates, hour-only, and in Python 3.14 even
  `24:00:00`, which it rolls over to the next day). So `time` must first fullmatch
  `[0-9]{4}-[0-9]{2}-[0-9]{2}(T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})?)?`;
  only then is `fromisoformat` called.
  - The grammar is what rejects hour 24. It uses `[0-9]`, not `\d`, because `\d` also matches
    Bengali digits.
  - Invalid calendar dates and offsets beyond ±23:59 pass the grammar but make `fromisoformat`
    raise `ValueError`.
  - `fromisoformat` **truncates** fractions beyond 6 digits (it doesn't round); `published_at`
    and the fingerprint get the truncated value.
  - Parsing and `.astimezone(UTC)` are both wrapped in `except (ValueError, OverflowError)`
    (`0001-01-01T00:00:00+06:00` overflows). The `timestamp` path catches
    `(OverflowError, ValueError)` too.
- **Integer sinks:** an integer stored later in a PostgreSQL `integer` column must be in
  `1 … 2**31 - 1`; larger values are treated as invalid, never passed on (a `DataError` would fail
  the whole import chunk).
- Values copied into `source_metadata` are `copy.deepcopy`'d verbatim (any JSON type, not
  validated). The adapter never mutates `payload`.

| target | source | rules |
|---|---|---|
| `source_record_id` | `postId` | absent → `missing_field`; not `str` → `invalid_type`; blank → `blank_value`; > 256 → `value_too_long` (all **error**, field `postId`). Otherwise verbatim (not stripped). |
| `text_original` | `text` | absent → `None` (no issue); `str` → verbatim, `''` stays `''`; other type → `invalid_type` (**error**, `text`). |
| `source_url` | `url` | absent → `None`; valid URL → verbatim; anything else → `invalid_url` (warning, `url`), `None`. |
| `published_at` | `time`, then `timestamp` | **`time`**, in this order: not `str`, fails the strict grammar, `fromisoformat` or `astimezone` raises, or outside R → `invalid_timestamp` (warning, `time`) and nothing else for `time`; otherwise naive (incl. date-only) → `naive_timestamp` (warning, `time`); otherwise aware → `.astimezone(UTC)`. **`timestamp`:** not int/float (bool rejected), `EPOCH + timedelta(seconds=x)` overflows, or outside R → `invalid_timestamp` (warning, `timestamp`); epoch **seconds**, fractions kept to µs. **Result:** valid `time` wins; if `timestamp` is also valid and `abs(difference) > 1 s` → `timestamp_mismatch` (warning, `timestamp`). Else valid `timestamp`. Else `None`. `missing_timestamp` (warning, `time`) only when **both** are absent. A naive `time` is never compared with `timestamp`. |
| `author_ref` | `user.id` | `user` absent or `user.id` absent → `missing_author` (warning, `user.id`); `user` not an object → `invalid_type` (warning, `user`); `user.id` not `str` → `invalid_type`, blank → `blank_value`, > 256 → `value_too_long` (warnings, `user.id`). All → `None`. **No fallback** to `facebookId`. |
| `source_metadata` | — | Always `adapter: "apify.facebook_posts"`, `adapter_version: 1`. Then, only for present keys: `time_original` ← `time`, `timestamp_original` ← `timestamp` (verbatim, even when invalid), `page_name` ← `pageName`, `page_url` ← `facebookUrl`, `top_level_url` ← `topLevelUrl`, `facebook_id` ← `facebookId`, `link` ← `link`, `input_url` ← `inputUrl`, `author_name` ← `user.name` (only if `user` is an object). `engagement` = object of the present keys `likes`, `comments`, `shares`, `topReactionsCount`, `viewsCount` and every top-level key that fullmatches `reaction[A-Z][A-Za-z]*Count`, under their source names; omitted when empty. Nothing else is copied (`feedbackId`, `collaborators`, `textReferences`, `pageAdLibrary`, `user.profileUrl`, `user.profilePic`, … stay in the raw payload). |
| `media` | `media[]` | absent → `()`; not a list → `invalid_type` (warning, `media`), `()`. For item *i*: not an object → `invalid_type` (warning, `media[i]`), skipped; `__typename` not exactly `"Photo"` (incl. absent) → `unsupported_media_type` (warning, `media[i].__typename`), skipped. A Photo gives `MediaRef(position=i, media_type="image", …)`: **`source_media_id`** ← `id` (absent → `None`; not `str` → `invalid_type`, blank → `blank_value`, > 256 → `value_too_long`, warnings at `media[i].id`, → `None`); an `id` already used by an earlier Photo of this record → `duplicate_media_id` (warning, `media[i].id`), item skipped, and processing of that item stops there (no `photo_image`/`uri`/`width` issues for it). **`photo_image`** not an object → `invalid_type` (warning, `media[i].photo_image`), treated as absent. **`source_url`** ← `photo_image.uri` if a valid URL, else `thumbnail` if a valid URL, else `None`; each inspected value that is present but invalid → `invalid_url` (warning, its path); `thumbnail` is inspected only when `uri` isn't valid. **`declared_width`/`declared_height`** ← `photo_image.width`/`height`: `int` in `1 … 2**31 - 1` → value; absent → `None`; anything else (incl. bool, 0, negative, `2**31`) → `invalid_type` (warning), `None`. **`source_metadata`**: `platform_alt_text` ← `ocrText`, `permalink` ← `url`, present keys only, verbatim. `ocrText` is the platform's generated description, **never OCR**. Skipped items leave gaps in positions. |

Video posts in the README have no `media` array (top-level `viewsCount`), so they import as
posts without media refs; `viewsCount` lands in `engagement`.

**Fingerprint.** Only when the record has no error:
```python
content_sha256 = canonical_json_sha256({          # app.ingestion.parsers
    "text": text_original,                         # str | None ('' and None differ)
    "published_at": published_at.isoformat() if published_at else None,   # UTC, "+00:00"
    "media": [[i, typename, media_id] for i, item in enumerate(media_list)],
})
```
- `media_list` is the raw `media` value if it is a list, else `[]`; it covers **every** item,
  including skipped ones: `typename` = `item["__typename"]` and `media_id` = `item["id"]` when
  the item is an object and the value is a `str` (verbatim, not validated), else `None`.
- Excluded: post `url`, media URLs, engagement, page/author fields, `ocrText`.
- By design: `text: null` and absent `text` fingerprint the same; a non-list `media` and absent
  `media` fingerprint the same; a `duplicate_media_id` item still appears in the media list.
- The definition is frozen for v1. Changing it needs `apify.facebook_posts` v2 and an ADR.

Tests (unit; synthetic values only: 16-digit IDs starting with `9`, `https://www.example.com/…`,
text containing "কাল্পনিক পোস্ট"; field names from the README, never its values):
- **Registry** (`test_adapter_registry.py`): latest and exact lookup; unknown ID and unknown
  version → `UnknownAdapterError`, which is a `KeyError`; `build_registry` with two adapters of
  the same `(adapter_id, version)` → `ValueError`; every registered adapter fullmatches
  `ADAPTER_PATTERN` / `PLATFORM_PATTERN` from `app.models.source` (`re.fullmatch`), has
  `version > 0`, and is keyed by its own `(adapter_id, version)`.
- **Invariants:** for each `NormalizedRecord` invariant, constructing a violating instance raises
  `ValueError`, and the message contains none of the values passed in.
- **Repr:** `repr()` of a normalized record built from the mixed Bangla record contains none of
  its text, author or URL strings.
- **A complete synthetic record** gives zero issues and the exact expected `NormalizedRecord`.
- **Every mapping row**, table-driven:
  - `postId` absent, `null`, int, bool, `""`, `"  "`, 257 chars (each its error code); 256 chars
    OK; whitespace kept verbatim; `source_record_id` still set when only `text` is invalid.
  - `text` absent/`null` → `None`, `""` → `""`; mixed Bangla text (combining marks, ZWJ U+200D,
    ZWNJ U+200C, emoji, Latin) byte-identical (`.encode()` equal); a list → `invalid_type` error.
  - `url`: http and https OK; `ftp:`, `javascript:`, relative, `https://` without host, leading
    space, embedded newline, NBSP inside the host, U+0085, U+2028, a path containing ZWNJ
    (known behaviour), int → `invalid_url`.
  - Timestamps: `Z`; `+06:00` converted to UTC; naive; date-only; garbage; non-string; exactly
    `2004-01-01T00:00:00Z` (in range) and `2100-01-01T00:00:00Z` (out of range); 2003; a naive
    value out of range (`invalid_timestamp` only, no `naive_timestamp`); non-ISO forms that
    `fromisoformat` would accept (`2023-11-15X10:00:00Z`, `20231115T100000Z`, `2023-W46-3`,
    `2023-11-15T10`, `…T10:00:00 Z`), `T24:00:00Z`, `T10:60:00Z`, Bengali digits
    (`২০২৩-১১-১৫`), `2023-02-30` and offset `+24:00` → `invalid_timestamp`;
    `0001-01-01T00:00:00+06:00` (overflow) → `invalid_timestamp`; a 6-digit fraction kept
    exactly; a 9-digit fraction truncated to 6 digits; int and fractional float `timestamp`; bool; string `"1700000000"`; a millisecond
    value (out of range); `10**30` (overflow); exactly 1 s apart (no issue) and 2 s apart
    (`timestamp_mismatch`); only `timestamp`; neither (`missing_timestamp`); naive `time` plus
    valid `timestamp` (`naive_timestamp`, uses `timestamp`); valid `time` outside R plus valid
    `timestamp` (`invalid_timestamp` on `time`, uses `timestamp`).
  - Author: `user` absent, `null`, a list; `user.id` absent, `null`, int, blank, 257 chars;
    `facebookId` without `user.id` → `author_ref is None` and `facebook_id` in metadata.
  - Metadata: only present keys; `null` omitted; `reactionLikeCount` and a README-absent
    `reactionSadCount` included; `reactionsFoo`, `"reactionLikeCount\n"` and unknown top-level
    fields not copied; values verbatim (a string count stays a string); no `engagement` key when
    none present.
  - Media: two Photos → positions 0 and 1; a `Video` at index 1 between two Photos → positions
    0 and 2; `media` not a list; an item not an object; `__typename` missing; `id` int; a repeated
    `id` → `duplicate_media_id`, second skipped with no further issues for it; invalid `uri` →
    `thumbnail`; `uri` absent with a valid `thumbnail` (no issue); valid `uri` with an invalid
    `thumbnail` (no issue: not inspected); invalid `uri` with `thumbnail` absent; width
    bool/0/-1/str/`2**31`/`10**12` → `None` + `invalid_type`; `ocrText` → `platform_alt_text`,
    `url` → `permalink`.
  - **Every row evaluated:** a record with every field invalid gives the exact expected tuple of
    issues, errors and warnings, in order.
- **Fingerprint:**
  - unchanged when only engagement, photo `uri`/`thumbnail`, post `url`, `pageName`, `ocrText` or
    `user` change;
  - changed when text changes, `""` vs absent text, `published_at` changes, a media `id`
    changes, a media item (even a `Video`) is added, or two items swap;
  - equal when the same instant comes from `time` in one record and only `timestamp` in another;
  - equal for `text: null` vs absent, and for non-list `media` vs absent; a duplicate-id item
    still changes it when removed;
  - **golden value:** one fixed synthetic record's `content_sha256` is pinned as a hex literal,
    so any change to the definition fails a test.
- **Rejected record:** `post is None`, `media == ()`, `content_sha256 is None`, the error issue
  present, `source_record_id` set when `postId` was valid.
- **Purity:** `copy.deepcopy(payload)` before; after `normalize`, `payload ==` the copy; mutating
  the result's nested `source_metadata` doesn't change `payload`; two calls give equal results.
- **No values in issues:** for a record with every field invalid, `json.dumps([i.to_json() for i in issues])`
  contains none of the record's string values.

Acceptance: `uv run pytest -q tests/unit/test_adapter_registry.py tests/unit/test_adapter_apify_facebook_posts.py`
passes; ruff and mypy strict clean; the full suite passes (no DB change).

#### Step 4b — M2-03b `posts` model + migration
Branch `feat/M2-03b-posts`, from `main` after 03a is merged.

Files:
- `backend/app/models/post.py` (`Post`), `backend/app/models/__init__.py` (export)
- `backend/app/models/source.py`: add `UniqueConstraint("id", "project_id", "source_platform", name="uq_data_sources_id_project_platform")`
- `backend/app/models/imports.py` (`RawRecord`): **replace** `uq_raw_records_id_project` (and its
  "Target for posts" comment) with `UniqueConstraint("id", "project_id", "source_record_id", name="uq_raw_records_id_project_source_id")`.
  The old two-column constraint has no consumer once posts use the three-column FK, and every
  raw-record insert would keep paying for its index; replacing it keeps the index count the same.
  Adding or dropping a constraint doesn't fire the append-only row trigger, and no row is
  modified. (The step 2 "as built" note that mentions it is history; leave it.)
- the migration `backend/migrations/versions/<rev>_posts.py` (`down_revision = "3b14d2b19efc"`)
- **Shared test helpers, as a mechanical move with no renames** (keeps the diff small):
  - `backend/tests/integration/helpers.py` gets `_expect_violation`, `_expect_db_error`, `_add`,
    `_hex32`, the SQLSTATE constants, `MIXED_TEXT`, `SHA_A`/`SHA_B` and the
    `_source`/`_batch`/`_record` factories, **keeping their current names**;
    `test_import_models.py` imports them instead of defining them.
  - `backend/tests/integration/conftest.py` gets the `project`, `source` and `batch` fixtures
    (importing fixtures between test modules trips ruff F811). No other integration module
    defines fixtures with these names.
  - Do the move as the first commit on the branch, so its review is separate from the new code.
    Steps 5 and 11 reuse these helpers.
- `backend/tests/integration/test_post_model.py`
- `docs/architecture/decisions/0006-…md`, with an "Amended" line:
  - §2: posts are append-only too (same trigger function), and the "later hardening" revoke list
    names `posts`;
  - §4: posts reference their raw record through `(raw_record_id, project_id, source_record_id)`,
    so the database pins a post's identity to the evidence it came from; posts carry
    `uq_posts_id_project` for project-scoped children (`post_media`, step 11);
  - §5: a data source's platform is now DB-enforced once it has posts (the composite FK); the
    adapter is still service-enforced;
  - "Open: erasure": also covers `posts.source_metadata` (`author_name`, `facebook_id`,
    `page_name`).
- `docs/plans/ROADMAP.md`: tick M2-03b.

`posts`

| column | type | constraints / notes |
|---|---|---|
| id | uuid PK (`uuid_pk()`) | `pk_posts` |
| project_id | uuid NOT NULL | `fk_posts_project_id_projects` → projects RESTRICT |
| data_source_id | uuid NOT NULL | the source that first imported the post; see composite FK |
| raw_record_id | uuid NOT NULL | the accepted record that created it; `uq_posts_raw_record_id` |
| source_platform | varchar(32) COLLATE "C" NOT NULL | `ck_posts_platform_format`: `^[a-z0-9_]+$` |
| source_record_id | varchar(256) COLLATE "C" NOT NULL | `ck_posts_source_record_id_not_blank` |
| source_url | text NULL | reference only, never fetched |
| published_at | timestamptz NULL | UTC |
| text_original | text NULL | exact; NULL = no `text`, `''` = empty |
| language_tag | varchar(35) NOT NULL | `ck_posts_language_tag_not_blank`; copied from the batch |
| author_ref | varchar(256) COLLATE "C" NULL | `ck_posts_author_ref_not_blank`: `author_ref IS NULL OR author_ref ~ '[^[:space:]]'` (D8) |
| source_metadata | jsonb NOT NULL default `'{}'::jsonb` | `ck_posts_source_metadata_object`: `jsonb_typeof(source_metadata) = 'object'` |
| created_at | timestamptz NOT NULL default `now()` | no `updated_at` (posts are append-only) |

Table constraints and indexes:
- `uq_posts_source_identity` UNIQUE (project_id, source_platform, source_record_id) — the D4 key.
- `uq_posts_id_project` UNIQUE (id, project_id) — target of composite FKs from project-scoped
  children (`post_media`, step 11), as `uq_data_sources_id_project` is for `import_batches`.
- `fk_posts_raw_record_identity` (raw_record_id, project_id, source_record_id) →
  `raw_records(id, project_id, source_record_id)` (target `uq_raw_records_id_project_source_id`,
  new in this migration), ON UPDATE NO ACTION (default), ON DELETE RESTRICT. The raw record must
  be in the post's project **and** carry the same `source_record_id`. Rejected records with a
  NULL `source_record_id` can never be referenced. (MATCH SIMPLE is enough: every referencing
  column is NOT NULL.)
- `fk_posts_data_source_project_platform` (data_source_id, project_id, source_platform) →
  `data_sources(id, project_id, source_platform)` (target `uq_data_sources_id_project_platform`,
  new in this migration), ON UPDATE NO ACTION (default), ON DELETE RESTRICT. Side effect:
  changing a data source's platform once it has posts fails with 23503 (ADR 0006 §5, now partly
  DB-enforced); updates that leave the key unchanged (name, description) still succeed.
- No secondary indexes in M2: no M2 query reads posts by date. The first slice that adds a
  backend post-list query adds an index for that query: M4-06 (its roadmap line includes the
  backend post-list endpoint and its index).
- Trigger `posts_append_only BEFORE UPDATE OR DELETE ON posts FOR EACH ROW EXECUTE FUNCTION
  campnet_reject_modification()` — reuses the function from `3b14d2b19efc`; message
  `"<TG_OP> on append-only table posts"`, SQLSTATE `55000`.
- Not enforced in the DB (step 5's job, tested there): the raw record is `accepted`, and it
  belongs to a batch of the post's data source.

Model: `source_metadata: Mapped[dict[str, Any]]` as `JSONB` (NOT NULL, so no `none_as_null`),
`default=dict`, `server_default=text("'{}'::jsonb")`; no relationships; patterns imported from
`app.models.source`. Model-level CHECKs use the short names (`name="source_record_id_not_blank"`),
as in `source.py`: the naming convention prepends `ck_posts_`. Unique and FK constraints take
their full names explicitly. All final names are ≤ 40 characters.
Declare the new unique constraints in the models (`DataSource`, `RawRecord`, `Post`) under
exactly the names the migration uses, so the drift test stays clean.

Blank checks: the adapter's `str.strip()` treats more characters as whitespace (NBSP, U+0085,
U+001C–U+001F) than PostgreSQL's `[[:space:]]`, so the adapter never passes a value the DB's
not-blank CHECKs would reject. Don't "align" the two.

Migration (autogenerate, then hand-edit): CHECK literals; explicit names ≤ 63 chars;
`sa.String(…, collation="C")`; before creating `posts`: create
`uq_data_sources_id_project_platform` and `uq_raw_records_id_project_source_id`
(`op.create_unique_constraint`), and drop `uq_raw_records_id_project`.
Downgrade: drop the trigger and the `posts` table, recreate `uq_raw_records_id_project`
(id, project_id), then drop the two new unique constraints. **Do not** drop
`campnet_reject_modification()`; `3b14d2b19efc` owns it.

Tests (integration, `db_session` + `begin_nested`; every negative test asserts SQLSTATE **and**
constraint name). PostgreSQL checks CHECKs first, then unique indexes (the first index it
inserts into wins), then FKs (AFTER triggers, in trigger-name order). **Each unique or FK case
violates exactly one constraint**, because two violations of the same kind report an
unpredictable one. A CHECK case may also break an FK (e.g. `source_platform="Facebook"`); that's
fine, since the CHECK always reports first. Concretely:
- the "same key twice" test uses two different raw records that carry the same
  `source_record_id` (different `record_index`, so `uq_raw_records_batch_index` holds);
- the blank-`source_record_id` CHECK test points at a raw record carrying the same blank value
  (`raw_records` has no not-blank CHECK);
- the "allowed" cases (same `source_record_id` on another platform, or in another project) each
  need their own raw record carrying that `source_record_id`, because of the identity FK and
  `uq_posts_raw_record_id`;
- the "two posts on one raw record" test keeps the raw record's `source_record_id` (so the
  identity FK holds) and puts the second post on a second data source with platform
  `synthetic_other` (so the D4 key differs);
- each FK test breaks exactly one of the three FKs;
- the "platform differs" test uses a valid-format platform such as `synthetic_other`.
- **Defaults:** `source_metadata == {}`; `id.version == 7`; the table has no `updated_at` column.
- **Round trip:** `MIXED_TEXT` in `text_original` and in a `source_metadata` value is
  byte-identical; `''` and `NULL` text stay distinct; `published_at` comes back UTC-aware.
- **CHECKs (23514):** blank `source_record_id`, blank `language_tag`, blank `author_ref`,
  `source_platform="Facebook"`, `source_metadata=[]`, and `source_metadata=None` (stored as JSON
  `null` → `ck_posts_source_metadata_object`).
- **Unique (23505):** same key twice → `uq_posts_source_identity`; two posts on one raw record →
  `uq_posts_raw_record_id`. Allowed: the same `source_record_id` on another platform (a second
  data source with platform `synthetic_other`) and in another project.
- **FKs (23503):** a raw record from another project, a missing raw record, a raw record whose
  `source_record_id` differs from the post's, and a rejected raw record (NULL
  `source_record_id`) → `fk_posts_raw_record_identity`; a data source from another project, and a `source_platform`
  that differs from the data source's → `fk_posts_data_source_project_platform`; updating
  `data_sources.source_platform` once a post exists → `fk_posts_data_source_project_platform`.
  Positive: renaming that data source (or changing its `description`) still succeeds.
- **Append-only (55000):** `UPDATE` and `DELETE` fail with the exact messages; `TRUNCATE posts`
  still works.
- **Delete protection:** deleting a data source that has posts but no import batches fails with
  23001 and `fk_posts_data_source_project_platform`. (Set-up: the post's raw record comes from a
  batch of a second data source on the same platform, which the DB allows, so only the posts FK
  blocks the delete.) The identity
  FK's ON DELETE RESTRICT can't be tested, because the `raw_records` trigger raises 55000 first;
  don't write a test for it.
- **Collation:** `collation_name = 'C'` for exactly `posts.source_platform`,
  `posts.source_record_id`, `posts.author_ref`.
- **Drift:** `test_migrations.py` unchanged and green.
- **Partial downgrade** (add to `test_migrations.py`, on its own fresh database): after
  `upgrade head` then `downgrade 3b14d2b19efc` (a fixed revision, so later migrations don't break
  the test), `posts`, `uq_data_sources_id_project_platform` and
  `uq_raw_records_id_project_source_id` are gone; `uq_raw_records_id_project` is back;
  `campnet_reject_modification()` and the trigger
  `raw_records_append_only` still exist; and, with a project, data source, batch and raw record
  inserted first (a row trigger doesn't fire on an UPDATE that matches no rows), an `UPDATE` on
  `raw_records` still fails with 55000.

Acceptance: `alembic upgrade head && alembic downgrade base && alembic upgrade head` on the dev
DB; the full suite passes, including integration.

#### Notes for later steps
- **Step 5 (import service):**
  - A `ParsedRecord` with an `issue` is `rejected` without calling the adapter; its issues are
    `[issue.to_json()]`. Otherwise call `normalize`; any `ERROR` → `rejected`. Store
    `[i.to_json() for i in record.issues]` for every outcome (warnings too).
  - `raw_records.source_record_id` ← `NormalizedRecord.source_record_id` (also for rejected);
    `content_sha256` ← `NormalizedRecord.content_sha256` (`None` for rejected, as the CHECK
    requires).
  - A post: `project_id`, `data_source_id`, `language_tag` from the batch; `source_platform` from
    the adapter; `raw_record_id` = the accepted raw record; the rest from `NormalizedPost`. Check
    once per batch that the adapter's platform equals the data source's; the FK would otherwise
    fail the chunk.
  - Never UPDATE or DELETE posts (trigger). The `TRUNCATE … posts …` teardown still works.
  - Always normalize from the parsed file, never from stored `jsonb` (numbers can print
    differently, step 3 note).
  - `content_changed` compares fingerprints of one definition. Only v1 exists in M2; a v2 must
    keep v1's fingerprint or come with an ADR on cross-version comparison.
  - `NormalizedRecord.media` is ignored until step 11.
- **Steps 6, 8, 9:** the data-source service validates `adapter` with `get_adapter` and copies its
  `source_platform`; the import job maps `UnknownAdapterError` to
  `ImportFileError(ADAPTER_UNAVAILABLE)`; the latest version is `get_adapter(id).version`.
- **Step 11 (media):**
  - Register `NormalizedRecord.media` for accepted records only (it is `()` for rejected ones).
  - `post_media.position` = `MediaRef.position`; gaps are expected.
  - Repeated media IDs inside one record are already removed (`duplicate_media_id`), so one
    record can't hit `uq_post_media_asset`.
  - `media_assets.source_metadata` ← `MediaRef.source_metadata`; declared dimensions are ints in
    `1 … 2**31 - 1` or `None` (fit the `integer` column and its `> 0` CHECK); `source_url` may be an expired signed URL — reference
    only; `source_platform` from the adapter.
- **M5 export / erasure:** `source_metadata.author_name`, `facebook_id` and `page_name` are
  identifying data outside the raw payload; the export and the erasure procedure (ADR 0006) must
  cover them.

### Step 5 — M2-04 Import service (no job, no HTTP)

> **As built (M2-04c):** `run_import(session_factory, batch_id, records, *, on_chunk, max_records,
> max_bytes)` with `chunk_records` in `app/ingestion/chunking.py` (500 records or 16 MiB) and
> `ParsedRecord.byte_size`; `on_chunk(session, stored)` gets the total stored for the batch. See
> `M2-04c-run-import.md`; the sketch below is the original design.

> **Split (2026-11-24):** M2-04a = `import_chunk` and `verify_batch_adapter` (plan
> `M2-04a-import-chunk.md`, built); M2-04b = `finalize_batch`; M2-04c = `run_import`, concurrency
> (split again the same day; fixtures and CLI are M2-04d). As built,
> `posts.find_by_source_ids` returns `dict[str, str]` (source ID → content hash of the post's raw
> record), not the `(post_id, sha)` tuple below, and `content_changed` compares with the original
> post (ADR 0006 §3).

Files:
- `backend/app/services/__init__.py`
- `backend/app/services/imports.py`
- `backend/app/repositories/{__init__,posts,raw_records}.py`
- `backend/tests/integration/test_import_service.py`

API (service functions take a `Session`; they never commit themselves except where stated):
- `existing_record_indexes(session, batch_id) -> set[int]`
  (`repositories.raw_records`).
- `import_chunk(session, *, batch: ImportBatch, adapter: SourceAdapter, records: Sequence[ParsedRecord]) -> ChunkResult`
  runs inside the caller's transaction:
  1. `SELECT pg_advisory_xact_lock(hashtextextended('campnet.import:' || :project_id, 0))`
     serializes imports per project, which makes "select existing, then insert" race-free.
  2. For each record without a parser issue: `adapter.normalize(payload)`. Error issues make the
     outcome `rejected`.
  3. Gather the candidate `source_record_id`s and load the existing ones with **one** query:
     `repositories.posts.find_by_source_ids(project_id, platform, ids) -> dict[id, (post_id, content_sha256 of its raw record)]`,
     which joins posts to raw_records. That is the N+1 guard.
  4. Decide the outcome:
     - a key already in the DB → `duplicate`, with `content_changed` comparing `content_sha256`;
     - a key seen earlier in this batch → `duplicate`, compared against that first occurrence;
     - otherwise → `accepted`.
  5. Insert raw_records with Core `insert(RawRecord)` and a list of dicts. The ids are generated
     app-side with `uuid.uuid7()`, so posts can reference them. Then insert posts for the
     accepted records.
  6. Return the counts.
- `finalize_batch(session, batch_id)` computes the counts and `issue_counts` with
  `GROUP BY outcome` and `jsonb_array_elements(issues)`, then sets `records_*`, `issue_counts`
  and `completed_at = now()` once. It raises if `completed_at` is already set. For a batch with
  no records or no issues it writes `{}` and zero counts, never NULL: `GROUP BY` over zero rows
  returns nothing, and `jsonb_object_agg` over zero rows returns NULL, either of which would
  violate `ck_import_batches_results_all_or_none`. Test an empty file.
- `run_import(session_factory, batch_id, records: Iterable[ParsedRecord], *, on_chunk: Callable[[Session, int], None] | None = None)`:
  1. Skip the indexes in `existing_record_indexes`.
  2. Chunk by `CHUNK_SIZE = 500`.
  3. For each chunk, open its own `with session_factory.begin():`, call `import_chunk`, then call
     `on_chunk(session, processed)`. Step 8 uses `on_chunk` to write progress and the heartbeat
     **in the same transaction**.
  4. Run `finalize_batch` in a final transaction.

Tests (integration; these need real commits because the service owns its transactions):
- **Fixture:** add a `committed_sessionmaker` fixture in `tests/integration/conftest.py`. It
  yields `get_sessionmaker()` against the package test DB. On teardown it truncates all M2 tables
  plus users/projects:
  `TRUNCATE posts, raw_records, import_batches, data_sources, project_memberships, projects, users RESTART IDENTITY CASCADE`.
  Guard the truncate with `is_test_database_url`.
- **Import results:**
  - Importing the fixture records gives the expected accepted/rejected/duplicate counts.
  - A second batch with the same records gives every valid record `duplicate`,
    `content_changed=false`, and no new posts.
  - A third batch with one changed `text` gives that record `content_changed=true`, and the post
    itself is unchanged.
  - A record duplicated inside one file: the first is `accepted`, the second `duplicate`.
- **Idempotency:** run `run_import` on the same batch twice (simulating a retry after a crash
  between chunks: pre-insert the first chunk, then run). The result is no duplicate raw records,
  no duplicate posts, and the counts are correct.
- **Concurrency:** two threads import overlapping records into the same project at the same
  time. Exactly one post exists per key, and there is no unique violation, thanks to the advisory
  lock.
- **Raw unchanged (§10.2 #1):** after the import, every `raw_records.payload` equals the parsed
  input, and an attempted UPDATE fails.
- **Rejected records:** a rejected record has a raw_records row with its issues, and no post.
- **Provenance consistency (not enforced by the DB; step 4b):** for every post, the raw record it
  points to is `accepted` and belongs to a batch of the post's `data_source_id`. (Matching
  `source_record_id` is enforced by `fk_posts_raw_record_identity`.)
- **Platform mismatch:** a data source whose `source_platform` differs from the adapter's fails
  the batch cleanly before any chunk is written, not with a chunk-level FK error.

Acceptance: the suite passes. In the repository/service code, only `finalize_batch` and (in later
steps) `processing_jobs` and `media_assets` transitions issue UPDATE statements.

### Step 6 — M2-04d/e/f Synthetic fixtures, dev CLI, demo generator

> **Split (2026-11-25), maintainer's choice:** M2-04d = the three fixture files and an end-to-end
> import test (`M2-04d-fixtures.md`); M2-04e = `services/{projects,data_sources}.py` and the
> `create-project` / `create-data-source` commands; M2-04f = the seeded generator and
> `make-demo-dataset`. **No images and no Pillow here:** import ignores media, so PNG generation
> and the Pillow dependency move to M2-07b (rule 7).

> **As built, M2-04e2 (2026-12-09, `M2-04e2-dev-cli.md`):** the CLI has `create-project` and
> `create-data-source` only; `make-demo-dataset` is M2-04f. It refuses any `APP_ENV` other than
> `development`/`test` (`settings.is_strict`). Exit codes: 0 done, 1 refused, 2 usage,
> **3 unexpected** (type name plus a fixed hint, never the text). A refusal is one stderr line;
> validation errors name the option (`--language`), not the service field. **No logging setup** (this
> replaces "service `worker`" below), and it never imports `app.main`.

Files:
- `backend/tests/fixtures/apify/facebook_posts_small.json`
- `backend/tests/fixtures/apify/facebook_posts_small.jsonl`, the same records as the `.json` file
- `backend/tests/fixtures/apify/facebook_posts_edge_cases.jsonl`
- `backend/app/devtools/__init__.py`, `backend/app/devtools/synthetic_apify.py`
- `backend/app/cli.py`
- `backend/app/services/{projects,data_sources}.py`
- `backend/pyproject.toml` (add `pillow` as a **runtime** dependency, since it is also used in
  step 12)
- `uv.lock`
- `backend/tests/unit/test_synthetic_apify.py`, `backend/tests/integration/test_cli.py`

Fixture rules (AGENTS.md rule 1):
- Every value is invented. Page names look like `Synthetic Page A`.
- IDs start with `9` and are 16 digits.
- URLs use `https://www.example.com/...`.
- Text is clearly fictional Bangla or mixed text, for example including the phrase
  "কাল্পনিক পোস্ট".
- Never copy anything from the real actor page beyond field *names*.

**`facebook_posts_small.*`** — about 6 records that cover:
- 2 photos in one post;
- a text-only post;
- a post with no `text`;
- Bangla with combining marks plus ZWJ/ZWNJ plus emoji plus Latin;
- a `Video` media item, which gives `unsupported_media_type`.

**`facebook_posts_edge_cases.jsonl`** has one record per case:
- missing `postId`;
- numeric `postId`;
- naive `time`, once with a valid `timestamp` and once without;
- `time`/`timestamp` mismatch;
- `"\u0000"`;
- `"\ud800"`;
- a non-object line;
- a malformed line;
- a blank line;
- the same `postId` twice.

Dev CLI (`python -m app.cli <command>`):
- Use argparse. Call `load_settings_or_exit()` and the logging configuration with service
  `"worker"`. If `Service` literal needs it, add `"cli"`.
- Exit code 0 on success, 1 for a validation error, with a one-line stderr message that never
  contains secrets.
- Commands:
  - `create-project --slug S --name N --language bn [--timezone Asia/Dhaka]` → prints the
    project id.
  - `create-data-source --project S --name N --adapter apify.facebook_posts` → prints the id.
    The platform comes from the adapter's `source_platform`. An unknown adapter exits 1.
  - `make-demo-dataset --out DIR [--posts 30] [--seed 1]`:
    - writes `DIR/facebook_posts.jsonl` and `DIR/media/<source_media_id>.png`;
    - images are generated deterministically with Pillow (solid colours plus simple shapes; no
      text rendering needed);
    - default `DIR` is `var/demo`, which is git-ignored. Refuse paths inside `tests/fixtures`.
- The services hold the rules: slug format, language not blank, adapter exists. The CLI only
  parses arguments and prints.

Tests:
- **Unit:** the generator is deterministic for a given seed, its output parses with zero issues
  through the parser and adapter, and its image files are valid PNGs.
- **Integration:**
  - CLI `main(argv)` creates a project and a data source;
  - a duplicate slug or data-source name exits 1;
  - an unknown adapter exits 1.

Acceptance:
- `uv run python -m app.cli make-demo-dataset --out ../var/demo` produces files.
- `git status` shows no new tracked data outside `backend/tests/fixtures/`.
- The suite passes.

### Step 7 — M2-06 Storage interface + local adapter
Refined and superseded by [M2-06-storage.md](M2-06-storage.md) (`ReadableBinary` input,
`IO[bytes]` from `open`, `*Error` exception names, `StorageNotConfiguredError`, per-level
directory modes, path-free OS errors).

Files:
- `backend/app/storage/__init__.py` (`build_storage(settings) -> ObjectStorage`)
- `backend/app/storage/base.py`
- `backend/app/storage/local.py`
- `backend/tests/unit/test_local_storage.py`

`base.py`:
- `StorageKind = Literal["imports", "media"]`
- `KEY_PATTERN = re.compile(r"(imports|media)/[0-9a-f]{32}")`
- `new_key(kind) -> str`, which returns `f"{kind}/{uuid.uuid4().hex}"`
- `@dataclass(frozen=True) class StoredObject` with fields `key`, `byte_size` and `sha256`
- errors: `StorageError`, `InvalidStorageKey(StorageError)`,
  `ObjectAlreadyExists(StorageError)`, `ObjectNotFound(StorageError)`,
  `ObjectTooLarge(StorageError)`
- `class ObjectStorage(Protocol)` with:
  - `backend_name: str`
  - `def put(self, key: str, source: BinaryIO, *, max_bytes: int) -> StoredObject` streams in
    64 KiB chunks, hashes and counts. Above `max_bytes` it raises `ObjectTooLarge` and leaves
    nothing behind. If the key exists it raises `ObjectAlreadyExists`.
  - `def open(self, key: str) -> ContextManager[BinaryIO]`
  - `def exists(self, key: str) -> bool`
  - No `delete`: objects are immutable, and retention comes later.

`local.py` — `LocalStorage(root: Path)`:
- The path is `root / kind / hex[:2] / hex`. Validate the key with `KEY_PATTERN.fullmatch`
  **before** building any path, then assert `path.resolve().is_relative_to(root.resolve())`.
- Write to `<dir>/.tmp-<uuid4hex>`, created `0o600`, then `fsync`. Then `os.link(tmp, final)`,
  which fails if the file exists, and always unlink the temp file. Create directories `0o750`.
- An error message never includes `root`, the path or the key, so callers can surface errors
  safely (rule 6).
- `build_storage`:
  - for `local`, build `LocalStorage(settings.local_media_root)`;
  - for `s3-compatible`, raise `StorageError("s3-compatible storage is not implemented yet")`.
    The API turns this into `SERVICE_UNAVAILABLE`.

Tests (unit, `tmp_path`):
- round trip: the SHA-256 and size match `hashlib`;
- invalid keys are rejected: `../x`, `imports/../../etc`, uppercase hex, the wrong kind, an
  absolute path, NUL;
- an existing key raises;
- an oversize put raises and leaves no final or temp files;
- `open` on a missing key raises `ObjectNotFound`;
- a symlinked root still resolves inside the root;
- error strings contain no paths.

Acceptance: the suite passes. `compose.yaml` needs no change: `backend` and `worker` already
share the `media` volume at `/var/lib/campnet/media`, and `worker-health` must not get it.

### Step 8 — M2-05a `processing_jobs`, import job, stale-job recovery
Split on 2026-12-10: M2-05a1 ([plan](M2-05a1-processing-jobs.md): table and state machine, with
attempt fencing, `clock_timestamp()` and `SKIP LOCKED` sweeps that supersede this step's SQL) and
M2-05a2 (job function, worker sweeps at startup and periodically, logging, end-to-end tests).

Files:
- `backend/app/models/job.py`
- the migration `<rev>_processing_jobs.py`
- `backend/app/repositories/jobs.py`
- `backend/app/services/jobs.py`
- `backend/app/processing/jobs.py`
- `backend/app/processing/import_job.py`
- `backend/app/worker.py` (startup sweep)
- `backend/app/core/logging.py` (allowlist)
- tests in `backend/tests/unit/test_jobs_service.py` and
  `backend/tests/integration/test_import_job.py`

`processing_jobs`

| column | type | notes |
|---|---|---|
| id | uuid PK | |
| project_id | uuid NOT NULL FK projects RESTRICT | index `(project_id, id)` |
| job_type | varchar(32) NOT NULL | CHECK in (`import`); later migrations extend |
| import_batch_id | uuid NULL, unique | composite FK (import_batch_id, project_id) → `import_batches(id, project_id)`; `ck_processing_jobs_import_target`: `(job_type = 'import') = (import_batch_id IS NOT NULL)` |
| status | varchar(16) NOT NULL default `queued` | CHECK in (`queued`,`running`,`succeeded`,`failed`) |
| attempts | integer NOT NULL default 0 | `0 <= attempts <= max_attempts` |
| max_attempts | integer NOT NULL default 3 | `> 0` |
| progress_done | integer NOT NULL default 0 | |
| progress_total | integer NULL | |
| error_code | varchar(64) NULL | sanitized stable code only |
| requested_by_user_id | uuid NULL FK users RESTRICT | |
| request_id | varchar(128) NULL | correlation |
| enqueued_at, started_at, heartbeat_at, finished_at | timestamptz NULL | always set from DB `now()` (no app clock) |
| created_at, updated_at | timestamptz | |

Also add a partial index `ix_processing_jobs_active` on `(status, heartbeat_at)`
`WHERE status IN ('queued','running')`.

`services/jobs.py` (all transitions are conditional UPDATEs with `RETURNING`; no read-modify-write):
- `create_import_job(session, batch, *, request_id) -> ProcessingJob` creates the job with
  status `queued`.
- `enqueue_job(redis, job: ProcessingJob)`:
  - calls `app.processing.queues.enqueue(Queue(DEFAULT_QUEUE, …), run_processing_job, args=(str(job.id),), job_id=f"pj-{job.id}-{job.attempts + 1}-{uuid4().hex[:8]}", job_timeout=IMPORT_JOB_TIMEOUT_S, result_ttl=0, failure_ttl=86_400)`;
  - then sets `enqueued_at = now()`.
  - Always enqueue through the existing `enqueue()` helper, which carries the request ID.
  - Verify the RQ 3 `enqueue_call` keyword names (`timeout` vs `job_timeout`; plan 0004 found
    `timeout`).
- `start_job(session, job_id) -> ProcessingJob | None`:
  ```sql
  UPDATE … SET status='running', attempts=attempts+1, started_at=now(), heartbeat_at=now(), error_code=NULL
  WHERE id=:id AND status='queued' AND attempts < max_attempts RETURNING *
  ```
  `None` means another delivery already took the job, so the job function returns without doing
  any work. This guards against RQ delivering a job twice.
- `heartbeat(session, job_id, progress_done)` sets `heartbeat_at = now()` and `progress_done` where
  `status = 'running'`. It runs inside the chunk transaction (the `on_chunk` hook).
- `succeed(session, job_id)` and `fail(session, job_id, code)` both act only `WHERE status='running'`.
- `requeue_or_fail(session, job_id, code)` puts the job back to `queued` if `attempts <
  max_attempts`; otherwise it becomes `failed` with `code`.
- `recover_stale_jobs(session, *, only_job_id=None) -> list[ProcessingJob]`:
  - **Lost workers:** `running` jobs with `heartbeat_at < now() - interval '5 minutes'` get
    `error_code='WORKER_LOST'`. Each becomes `queued` if it has attempts left, else `failed`.
  - **Never started:** `queued` jobs with `coalesce(enqueued_at, created_at) < now() - interval '10 minutes'`
    are returned for re-enqueue.
  - It returns the jobs that need an enqueue. The caller enqueues after commit.
  - Duplicate enqueues are harmless because of the `start_job` guard.

Job function (`processing/jobs.py`):
`run_processing_job(processing_job_id: str) -> None` opens sessions through
`get_sessionmaker()`, calls `start_job`, and dispatches on `job_type` to `import_job.run`.

`import_job.run(session_factory, storage, job)`:
1. Load the batch. Get the adapter with `get_adapter(batch.adapter, batch.adapter_version)`. If
   it's missing, raise `ImportFileError(ADAPTER_UNAVAILABLE)`.
2. Open the file through `storage.open(batch.file_storage_key)`. Re-hash it and compare with
   `file_sha256`; on a mismatch raise `FILE_INTEGRITY_ERROR`.
3. Run the pre-pass (`validate_json_array` or `count_jsonl_records`) and set `progress_total`.
   Heartbeat at least every 10 000 records during the pre-pass.
4. Reopen the file and call `run_import(...)` with `on_chunk = heartbeat`.
5. On success: `finalize_batch`, then `succeed`.

Error handling (job function):
- `ImportFileError` → `fail(code)`. This is permanent; return normally.
- `ObjectNotFound` → `fail('FILE_MISSING')`.
- Transient errors (`sqlalchemy.exc.OperationalError`, `redis.exceptions.ConnectionError`,
  `StorageError` other than not-found):
  - call `requeue_or_fail(code='TRANSIENT_ERROR')`;
  - if requeued, `enqueue_job` (best effort);
  - re-raise, so RQ records the failure.
- Anything else → `fail('INTERNAL_ERROR')`, log `exc_type` only, re-raise.
- No payload, text, filename or path is ever logged.

Worker (`app/worker.py` `main`):
- Before `.work()`, and only when `args.queue == DEFAULT_QUEUE`, run
  `recover_stale_jobs` + enqueue inside `try/except Exception`. It logs `exc_type`, and a failure
  never prevents startup.
- `worker-health` must stay DB-free; that is why the sweep is gated on the queue.

Logging (`app/core/logging.py`):
- Extend `ALLOWED_EXTRA_FIELDS` with `processing_job_id`, `job_type`, `import_batch_id`,
  `records_total`, `records_accepted`, `records_duplicate` and `records_rejected`.
- Log "import finished" with the counts, and "import failed" with `code`.

Tests:
- **Unit (fake session or pure functions where possible):** the state-transition table — what
  every start/succeed/fail/requeue does from every status — and the `job_id` format.
- **Integration (`committed_sessionmaker`, `redis_client`, `LocalStorage(tmp_path)`,
  `CorrelatedSimpleWorker` in burst mode on `default`, as in `test_worker_health.py`):**
  1. Put the fixture file in storage, create the batch and job, enqueue, and run the burst
     worker. The job ends `succeeded`, the counts match step 5, and `progress_done ==
     progress_total`.
  2. Enqueue the same job twice: the second delivery is a no-op, and `attempts == 1`.
  3. Crash recovery:
     - Pre-insert half of the raw records, set the job to `running` with
       `heartbeat_at = now() - 6 min`, then call `recover_stale_jobs`. The job comes back
       `queued` with `WORKER_LOST`.
     - Enqueue and run it: it ends `succeeded`, nothing is duplicated, and `attempts == 2`.
  4. Attempts exhausted: `attempts == max_attempts` → `failed` with `WORKER_LOST`.
  5. A corrupted stored file (tests write the bytes directly in `tmp_path`) → `failed` with
     `FILE_INTEGRITY_ERROR`.
  6. A malformed JSON array → `failed` with `INVALID_JSON`, and no raw records are written,
     because the pre-pass runs before any insert.
  7. A queued job never enqueued (`enqueued_at` 11 min ago) is returned by the sweep.
  8. Log lines for the job carry the `job_id` and contain no record text: capture them and assert
     that the synthetic Bangla text is absent.
- **Test settings:** worker code reaches storage through `build_storage(get_settings())`. Tests
  monkeypatch `LOCAL_MEDIA_ROOT` to `tmp_path` and clear the settings cache, or inject a storage
  factory. Prefer a module-level `get_storage()` with `lru_cache` that tests can override.

Acceptance:
- The suite passes.
- **Manual check (Docker):** create the project and data source with the CLI, put a file through
  a Python shell or a test helper, and the `worker` logs "import finished".

### Step 9 — M2-05b Import HTTP API (dev/test only)
Files:
- `backend/app/api/v1/imports.py`, `backend/app/api/v1/jobs.py`
- `backend/app/schemas/{__init__,imports,jobs}.py`
- `backend/app/api/deps.py` (`get_current_actor`, `get_storage_dep`)
- `backend/app/main.py` (conditional mount)
- `backend/app/core/errors.py` (new codes)
- `backend/app/services/imports.py` (`create_import`)
- `backend/pyproject.toml` (add `python-multipart`)
- `uv.lock`
- `backend/tests/integration/test_imports_api.py`
- `backend/tests/unit/test_errors.py` (extend)

Mounting (`create_app`):
```python
if settings.app_env in RELAXED_ENVS:   # from app.core.config — dev/test only until M4-02 (ADR 0006)
    app.include_router(imports.router, prefix="/api/v1")
    app.include_router(jobs.router, prefix="/api/v1")
```
- At startup, log one warning: "unauthenticated ingestion routes enabled (development/test only)".
- `get_current_actor()` returns `Actor(user_id=None, kind="dev-anonymous")`. Every new route
  depends on it, so M4-02 has a single place to replace.

Errors (`app/core/errors.py`):
- Add `CONFLICT`, `PAYLOAD_TOO_LARGE`, `UNSUPPORTED_MEDIA_TYPE`, `LENGTH_REQUIRED` and
  `SERVICE_UNAVAILABLE`, each with a fixed message.
- Map statuses 409, 411, 413, 415 and 503 in `_STATUS_CODES`.
- Update `test_errors.py` if it enumerates the codes.

Endpoints (all JSON responses use the standard envelope on error; IDs are UUIDs; timestamps are
ISO 8601 UTC):

1. **`POST /api/v1/projects/{project_id}/imports`** → 202, with `Location: /api/v1/imports/{id}`.
   - **Form fields:**
     - `file` (UploadFile)
     - `data_source_id` (uuid)
     - `format` (`json`|`jsonl`)
     - `language_tag` (optional; default `project.default_language`; regex
       `^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$`)
     - `duplicate_policy` (optional, only `skip_existing`)
   - **Size checks:** these run in a dependency that executes before the form is parsed. A
     missing `Content-Length` → 411 `LENGTH_REQUIRED`. `Content-Length > max_upload_bytes + 1 MiB`
     → 413 `PAYLOAD_TOO_LARGE`. After that, `storage.put(..., max_bytes=max_upload_bytes)`
     enforces the real limit (413).
   - **Lookups:**
     - Project not found → 404.
     - Project archived → 409 `CONFLICT`.
     - Data source not in this project → 404, so another project's IDs aren't revealed.
   - **Steps:**
     1. Put the file in storage (`new_key("imports")`).
     2. In one transaction, insert `import_batches` (adapter and version from the data source
        plus the registry's latest version, `app_version`, the sanitized filename) and
        `processing_jobs`, then commit.
     3. Enqueue. If Redis fails: log `exc_type`, keep the job `queued` (the sweep re-enqueues
        it) and still return 202.
     4. Call `recover_stale_jobs` (best effort).
   - **Filename sanitization:** basename only, control characters removed, ≤ 255 characters, may
     be empty.
   - **Response:** `ImportBatchOut` + `JobOut` + `same_file_batch_ids` (up to 5 earlier batch IDs
     in this project with the same `file_sha256`).
2. **`GET /api/v1/projects/{project_id}/imports?limit=50&before=<uuid>`** — newest first,
   keyset pagination on `id` (UUIDv7 is time-ordered). `limit` is between 1 and 200.
3. **`GET /api/v1/imports/{import_id}`** — batch, job status, progress, `error_code`, and the
   counts/`issue_counts` once finished. Before responding, run the lazy recovery
   `recover_stale_jobs(only_job_id=…)` and enqueue if needed.
4. **`GET /api/v1/imports/{import_id}/records?outcome=rejected|duplicate|accepted&after_index=-1&limit=100`**
   — per-record report: `record_index`, `line_number`, `source_record_id`, `outcome`, `issues`,
   `content_changed`. **Never** `payload` or text. Keyset pagination on `record_index`; the
   response includes `next_after_index`.
5. **`GET /api/v1/jobs/{job_id}`** — generic job status: type, status, attempts, progress,
   `error_code` and timestamps. Never the RQ internals.

Tests (integration):
- **Fixture:** add an `ingestion_client` fixture. It uses the real `get_db`, with no
  `db_session` override, because the worker must see committed data. It combines
  `committed_sessionmaker` with storage in `tmp_path`.
- **Happy path:** upload the JSONL fixture → 202. Run a burst worker, then `GET` the import →
  `succeeded` with counts; `GET` records?outcome=rejected lists the edge cases with their codes.
- **Report safety:** the report response body contains none of the synthetic text strings (rule 6).
- **Re-import:** upload the same file again → 202, `same_file_batch_ids` contains the first
  batch, every record is a duplicate, and there are 0 new posts. This is the M2 exit criterion,
  in a test.
- **Byte-exact storage:** the stored object's bytes equal the uploaded bytes exactly, and its
  SHA-256 equals `file_sha256` (§10.2 #1).
- **Client errors:**
  - an oversize body → 413 envelope, and no storage object, batch or job is created;
  - a missing `Content-Length` → 411;
  - an unknown or other project's data source → 404;
  - an archived project → 409;
  - a bad `format`, `language_tag` or `duplicate_policy` → 422 `VALIDATION_ERROR` with field
    details and no echoed values.
- **Redis down at enqueue:** use a client pointed at an unused port → 202, and the job stays
  `queued`.
- **Production:** an app built with `tests.support.settings.secure_settings()` (production)
  returns 404 for every new route and hides them from OpenAPI.
- **Pagination:** imports list and records report, at the boundaries.

Acceptance:
- The suite passes.
- **Docker:**
  1. `docker compose up --build -d` (new deps), then `alembic upgrade head`.
  2. Create a project and data source with the CLI, then generate the demo dataset.
  3. Upload through `http://localhost:8000/api/docs`; the status reaches `succeeded`.
  4. A second upload reports every record as a duplicate.

### Step 10 — CP-1 Curator checkpoint (maintainer-run)
File: `docs/testing/CP-1-import.md`, written by the implementer and executed by the maintainer.
- **Format:** a numbered "do X → expect Y" script with a results table (date, tester, pass/fail,
  notes).
- **Setup:**
  - `APP_ENV=development`, synthetic data only;
  - the CLI to create a project and data source;
  - `make-demo-dataset`;
  - `cp` of the edge-case fixture.
- **Steps:**
  1. Upload the demo JSONL through `/api/docs`, then poll the import until it succeeds.
  2. Read the counts.
  3. Upload the edge-case file and read the rejected and duplicate records with their reason
     codes; check each one against the table in this plan.
  4. Re-upload the demo file and confirm 0 accepted, all duplicates and `content_changed=false`.
  5. Upload a variant with one edited text, which gives `content_changed=true`.
  6. Confirm `/api/v1/imports` is a 404 with `APP_ENV=production` (a separate container run with
     secure settings, or skip with a note).
  7. `docker compose stop worker` mid-import; check the status after 5 min, then start the worker
     and check that the job resumes and succeeds (the killed-worker recovery).
- Acceptance: the maintainer records the results. The implementer does not tick CP-1.

### Step 11 — M2-07a `media_assets` + `post_media` + registration
Files:
- `backend/app/models/media.py`, the migration `<rev>_media_assets_post_media.py`
- `backend/app/repositories/media.py`, `backend/app/services/media.py`
  (`register_media_refs`)
- `backend/app/services/imports.py` (call it for the accepted records in `import_chunk`)
- `backend/tests/integration/test_media_registration.py`

`media_assets`

| column | type | notes |
|---|---|---|
| id | uuid PK | |
| project_id | uuid NOT NULL FK projects RESTRICT | unique `uq_media_assets_id_project` (id, project_id): target of the `post_media` composite FK |
| source_platform | varchar(32) COLLATE "C" NOT NULL | |
| source_media_id | varchar(256) COLLATE "C" NULL | partial unique `uq_media_assets_source_identity` (project_id, source_platform, source_media_id) WHERE source_media_id IS NOT NULL |
| source_url | text NULL | reference only; never fetched in M2 |
| media_type | varchar(16) NOT NULL | CHECK in (`image`) |
| declared_width, declared_height | integer NULL | from source; untrusted, `> 0` |
| source_metadata | jsonb NOT NULL default `'{}'` | e.g. `platform_alt_text`, `permalink` |
| file_status | varchar(16) NOT NULL default `pending` | CHECK in (`pending`,`stored`) — `failed`/`skipped` added with M2-08 |
| storage_backend | varchar(32) NULL | |
| storage_key | varchar(128) COLLATE "C" NULL unique | `^media/[0-9a-f]{32}$` |
| original_filename | varchar(255) NULL | sanitized display only |
| mime_type | varchar(64) NULL | |
| byte_size | bigint NULL | |
| sha256 | char(64) COLLATE "C" NULL | index `(project_id, sha256)` (later similarity analysis; **not** unique) |
| width, height | integer NULL | actual, from the file |
| stored_at | timestamptz NULL | |
| created_at, updated_at | timestamptz | |

Add the CHECK `ck_media_assets_stored_fields`:
`(file_status = 'stored') = (storage_key IS NOT NULL AND mime_type IS NOT NULL AND byte_size IS NOT NULL AND sha256 IS NOT NULL AND width IS NOT NULL AND height IS NOT NULL AND stored_at IS NOT NULL)`.

`post_media`:
- columns: `id` uuid PK; `project_id` uuid NOT NULL (FK projects RESTRICT); `post_id`;
  `media_asset_id` (indexed); `position` integer NOT NULL `>= 0`; `created_at`.
- composite FKs keep both ends in the link's project (ADR 0006 §4):
  `fk_post_media_post_project` (post_id, project_id) → `posts(id, project_id)` (target
  `uq_posts_id_project`, from 03b) and `fk_post_media_media_asset_project`
  (media_asset_id, project_id) → `media_assets(id, project_id)` (target
  `uq_media_assets_id_project`, added to `media_assets` in this step); both ON DELETE RESTRICT;
- unique `uq_post_media_position` on (post_id, position);
- unique `uq_post_media_asset` on (post_id, media_asset_id).

Registration, inside `import_chunk` and after the posts insert, for **accepted** records only:
1. `INSERT … ON CONFLICT (project_id, source_platform, source_media_id) WHERE source_media_id IS NOT NULL DO NOTHING`.
2. One `SELECT` to resolve the IDs.
3. Insert `post_media` with the original `position`.

A ref with no `source_media_id` always creates a new asset. Duplicate records register nothing.
Batches imported before this step have no media references; this is documented, and there is no
backfill (synthetic data only).

Tests (integration):
- **Ordering (§10.2 #3):** a post with 2 photos gets positions 0 and 1 in source order, and a
  skipped `Video` leaves a gap.
- **Shared photo:** the same `source_media_id` in two posts gives one asset with two `post_media`
  rows.
- **Re-import:** re-importing creates no new assets or links.
- **Status consistency:** a `pending` asset has all file fields NULL, and the CHECK rejects a
  partial `stored`.
- **Isolation:** assets don't collide across projects. A `post_media` row with a post in project
  A, an asset in project B and `project_id = A` fails with 23503 and
  `fk_post_media_media_asset_project` only; the mirrored case (post in B, asset in A,
  `project_id = A`) fails with `fk_post_media_post_project` only.

Acceptance: the suite passes; the step 9 tests still pass, with the media counts now visible in
the DB.

### Step 12 — M2-07b Attach media files (API + CLI)
Files:
- `backend/app/services/media.py` (`attach_media_file`)
- `backend/app/ingestion/media_validation.py` (sniff + Pillow)
- `backend/app/api/v1/media.py` and `backend/app/schemas/media.py`, mounted under the same
  dev/test guard
- `backend/app/cli.py` (`attach-media`)
- tests: `backend/tests/unit/test_media_validation.py` and
  `backend/tests/integration/test_media_attach.py`

Validation (`media_validation.py`):
- `sniff_image_type(head: bytes) -> str | None`, using magic bytes:
  - JPEG `FF D8 FF`;
  - PNG `89 50 4E 47 0D 0A 1A 0A`;
  - GIF `GIF87a`/`GIF89a`;
  - WebP `RIFF????WEBP`.
- `read_dimensions(path_or_stream) -> (w, h)` uses Pillow with
  `Image.MAX_IMAGE_PIXELS = 50_000_000`. It calls `Image.open` and `.verify()`, then reopens to
  read the size. Convert `DecompressionBombError`/`DecompressionBombWarning` (escalate the warning
  to an error) and any `PIL` exception into `UnsupportedMedia`.
- Ignore the extension and the client-supplied content type completely.
- Size limit: `max_upload_bytes`.

Service `attach_media_file(session, storage, media_id, stream, filename) -> MediaAsset`:
1. Write the stream to storage (`new_key("media")`) with `max_bytes`.
2. Sniff the type and read the dimensions from the stored object.
3. Conditional UPDATE `WHERE id=:id AND file_status='pending'`, setting `stored`, the file fields
   and `stored_at = now()`.
4. Zero rows updated → `CONFLICT` (already stored) or `NOT_FOUND`.
5. If validation fails after the put, the orphan object is left in storage (no delete in M2) and
   **logged by key-less message**. Document this as a known orphan case. To keep orphans rare,
   prefer validating a temp spool *before* the put: spool to a `tempfile.SpooledTemporaryFile`
   bounded by `max_bytes`, validate, then `put`.

API (dev/test only, `get_current_actor`):
- `PUT /api/v1/media/{media_id}/file` (multipart `file`) → 200 `MediaAssetOut`.
  - 415 `UNSUPPORTED_MEDIA_TYPE` for a non-image or a decompression bomb;
  - 413 / 411 as in step 9;
  - 409 if already stored;
  - 404 if the asset is unknown.
- `GET /api/v1/posts/{post_id}/media` → ordered `[{position, media_asset}]`, with metadata only;
  `storage_key` is **never** returned (rule 6).

CLI:
- `attach-media --project SLUG --dir DIR` attaches each `DIR/<source_media_id>.<ext>` to the
  pending asset with that `source_media_id` in that project.
- It prints counts only: attached / not-found / already-stored / rejected.
- It refuses symlinks and anything that isn't a regular file.

Tests:
- **Unit:**
  - sniffing for every allowed type;
  - a renamed `.png` that is really text → rejected;
  - a truncated PNG → rejected;
  - a bomb (a tiny PNG header declaring 100 000×100 000; generate it with Pillow or craft the
    bytes) → rejected;
  - a valid generated image → the correct dimensions.
- **Integration:**
  - attach a generated PNG → `stored`, the SHA-256 matches, `width`/`height` are the real values
    (not the declared ones);
  - a second attach → 409;
  - a GIF disguised as `.jpg` → accepted as `image/gif`;
  - a text file → 415, and the asset stays `pending`;
  - the CLI bulk-attaches the demo media dir;
  - `GET /posts/{id}/media` returns them in order with no `storage_key` anywhere in the body;
  - production settings → 404.

Acceptance:
- The suite passes.
- **Docker demo:** import, then `attach-media --dir /path/in/container` (copy the demo dir in, or
  mount `var/demo`; note how in the CP doc), then `GET /posts/{id}/media` shows `stored` assets.

---

## 5. Testing strategy
- **New unit tests (no Docker):**
  - parser;
  - adapter mapping;
  - issue codes;
  - storage adapter;
  - media validation;
  - job state-transition logic;
  - synthetic generator;
  - error codes.
- **New integration tests (Postgres + Redis):**
  - model constraints, collation and the append-only trigger;
  - import service: idempotency, concurrency, duplicates, `content_changed`;
  - job lifecycle with an in-process `CorrelatedSimpleWorker`, crash recovery and the
    duplicate-delivery guard;
  - the HTTP API end to end, re-import, size limits, the production 404, and no leaks;
  - media registration and attach.
- **Research checks (§10.2) covered:**
  - #1 raw unchanged: the file bytes and the jsonb, plus the trigger;
  - #2 the duplicate policy on re-import;
  - #3 multi-image ordering;
  - #11 synthetic data only.
  - #7 (cross-project) is partly covered: data sources and posts are scoped by project and give
    404s, but real authorization is M4-02.
- **Unicode:** every step that touches text includes Bangla combining marks, ZWJ/ZWNJ, emoji
  and mixed script, and checks the stored values are byte-identical.
- **Leak checks:** API and log assertions that the synthetic post text, storage keys, paths and
  filenames never appear in responses (except the sanitized `original_filename` field) or in logs.
- **Existing tests that must keep passing unchanged in intent:**
  - `tests/unit/*`, including `test_config.py` (ADR 0004 guard), `test_logging.py` (allowlist
    behaviour; extend it, don't relax it), `test_errors.py` (extended) and `test_health.py`;
  - `tests/integration/test_migrations.py` (single head, up/down/up, **no model drift**);
  - `test_identity_models.py`, `test_worker_health.py` and `test_harness.py`.
- **CI** (`.github/workflows/ci.yml`) needs no changes: new dependencies come in through
  `uv sync --frozen`. Confirm the `compose` job still builds.
- **Test isolation:**
  - `db_session` (rollback) is for model and constraint tests.
  - `committed_sessionmaker` and `ingestion_client` (truncate on teardown) are for anything that
    goes through the worker or service-owned transactions.
  - Never use both in one test.
  - Integration tests must not run in parallel (they share a Redis DB).

## 6. Risks and early detection
| Risk | Detect early | Mitigation |
|---|---|---|
| Streaming JSON parser alters or chokes on input (found in step 3: ijson) | step 3 tests | own byte scanner + strict `json.loads` per record; resolved |
| Alembic reports spurious diffs for `COLLATE "C"` columns | `test_migrations.py` in step 2 | align model `collation=` with migration; add explicit collation test |
| Apify output differs from README example (actor updated, video/shared posts) | rejection/warning spikes in CP-1 reports; unknown fields stay in raw | adapter is versioned; add `apify.facebook_posts` v2 rather than changing v1 semantics |
| Starlette spools the whole multipart body to disk before the handler runs (disk-fill) | step 9 oversize test | Content-Length pre-check; dev/test only; reverse-proxy body limit in M6 deployment guide |
| Test flakiness from committed data + RQ burst worker | run integration suite 3× in step 8 | truncate fixture; flush Redis DB 15; no parallel runs |
| Job stuck `running` after horse kill / OOM | step 8 recovery tests; CP-1 step 7 | heartbeat + sweep at worker start, import creation, lazy on status; `max_attempts` bound |
| RQ duplicate delivery / re-enqueue races | step 8 "enqueue twice" test | guarded `queued→running` UPDATE |
| Records PostgreSQL can't store (`\u0000`, lone surrogates, NaN) crash a chunk | step 3 unit + step 2 jsonb test | parser rejects them as issues before insert |
| `content_changed` too noisy (engagement churn) or too quiet | CP-1 steps 4–5 | fingerprint excludes engagement and all URLs (signed CDN URLs change between scrapes); ADR 0006 §3 |
| Partial imports visible while a job runs (chunk commits) | — | acceptable for M2 (no task creation yet); status shows `running` |
| Orphan media objects after failed validation | step 12 tests | validate before `put`; no delete in M2, noted for the retention slice |
| Slices exceed ~400 lines (steps 5, 8, 9, 12) | `git diff --stat` before review | split (e.g. 8 → model+service / job+worker; 9 → POST / GET endpoints) and update roadmap |

## 7. Definition of done for M2
1. Steps 0–9, 11 and 12 are merged to `main`. Every roadmap item is ticked except CP-1, which the
   maintainer ticks, and M2-08, which stays deferred.
2. ADRs 0005 and 0006 are accepted.
3. `cd backend && uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run pytest -q`
   passes, the integration suite passes against PostgreSQL 18 and Redis 8, and CI is green.
4. The Docker stack works:
   - `docker compose up --build -d`;
   - `alembic upgrade head`;
   - CLI project and data-source creation;
   - the demo import through `/api/docs` reaches `succeeded`;
   - a re-import reports every record as a duplicate with 0 new posts;
   - the stored file's SHA-256 matches `import_batches.file_sha256`;
   - media attach works.
5. CP-1 has been run by the maintainer with its results recorded in `docs/testing/CP-1-import.md`.
6. The exit criterion has been shown by both an automated test (step 9) and CP-1: repeated
   imports, no unintended duplicates, the original payload preserved.
7. Nothing sensitive leaks: no payload, text, storage keys or paths in responses or logs, and the
   tests prove it.
8. No real data is anywhere in the repo or its history. The fixtures are synthetic and the
   generator writes only to git-ignored `var/`.
9. Production mode does not expose any M2 route.

## 8. Notes for the implementer
- **Read first:**
  - `AGENTS.md` (rules 1–7);
  - plans 0003 (model conventions, constraint naming, SQLSTATE-plus-constraint-name test style)
    and 0004 (RQ behaviour, `enqueue()`, worker mixin);
  - ADR 0003 (tracebacks only in development) and ADR 0004 (settings guard).
  - The private design doc `docs/private/DEVELOPER_DOCUMENTATION.md` (§4.1–4.3, §5, §6.3,
    §10.2, §11.3) may be read but **never copied** into tracked files.
- **Process:**
  - One step means one branch from `main`.
  - Stop for maintainer review before every commit.
  - **Never push** and never open a PR without explicit permission.
  - Never use `docker compose down -v`.
  - No `Co-Authored-By` trailer in commits.
- **Migrations:**
  - Autogenerate, then hand-edit.
  - CHECK values are literals; never import `app` in a migration.
  - Every constraint gets an explicit name of at most 63 characters.
  - Downgrade runs in reverse order.
  - The existing revision `6839508a2a5f` must not be edited.
- **Nullable JSONB columns:** declare them as `JSONB(none_as_null=True)`. Otherwise SQLAlchemy
  stores Python `None` as the JSON value `null`, which slips past `IS NULL` CHECKs (found in
  step 2).
- **Project consistency:** a child row that carries both `project_id` and a parent from the same
  project uses a composite FK to the parent's `(id, project_id)` unique constraint. Step 2 does
  this for `import_batches` → `data_sources` via `uq_data_sources_id_project`. Do the same for
  `posts` (step 4) and `processing_jobs` (step 8) where they reference project-scoped parents.
- **Enum columns** are text plus CHECK, not native PG enums. Add parametrized "every value
  inserts" tests, because Alembic does not compare CHECKs or server defaults.
- **Timestamps:**
  - Use DB `now()` for every server-side timestamp (heartbeat, `started_at`, `stored_at`,
    `completed_at`). App/DB clock skew already tripped a CHECK in M1-04.
  - `updated_at` is bumped only by ORM updates. Core `update()` statements must set it
    explicitly.
- **Immutability:**
  - Never `UPDATE` or `DELETE` `raw_records` or `posts`; both have append-only triggers (posts
    from M2-03b).
  - `import_batches` is updated exactly once, at finalize.
  - `media_assets` gets one `pending→stored` transition.
  - Job rows change only through the guarded transitions.
- **Rule 6, no leaks:**
  - Never log or return payloads, post text, filenames, storage keys, filesystem paths, SQL or
    exception messages. Use `exc_type` and stable codes.
  - Every new `extra` log field must be added to `ALLOWED_EXTRA_FIELDS`, or it is silently
    dropped.
- **Hashes:**
  - Both formats decode records with the same strict `json.loads`, so the JSON and JSONL hashes match.
  - Python `json` keeps the **last** duplicate key. That's acceptable because the exact file is
    preserved. Don't try to detect duplicate keys in M2.
- **`media[].ocrText`** is a platform-generated description. Store it as
  `source_metadata.platform_alt_text` and never feed it into OCR tables (M3).
- **Fixtures:** `.gitignore` ignores `*.jsonl` except under `backend/tests/fixtures/**`, so JSONL
  fixtures must live there. Demo output goes to `var/` (ignored).
- **Compose:**
  - `backend` and `worker` already share the `media` volume.
  - Don't give `worker-health` DB or media access; the startup sweep is gated to `--queue default`.
  - New dependencies need `docker compose build`.
- **Do NOT change:**
  - health endpoint behaviour or response shapes;
  - the ADR 0004 guard semantics;
  - the `enqueue()` signature;
  - the integration-harness safety guards (`is_test_database_url`, the Redis DB-0 refusal);
  - the existing migrations (never edit an applied revision);
  - the existing models, except for changes a step names explicitly (03b adds
    `uq_data_sources_id_project_platform` to `DataSource`, and replaces
    `uq_raw_records_id_project` with `uq_raw_records_id_project_source_id` on `RawRecord`);
  - CORS/middleware order in `create_app`.
- **When to stop and ask instead of guessing:**
  - a real Apify export contradicts the mapping table;
  - a step needs a new dependency not named here;
  - a slice exceeds ~400 lines;
  - a test shows `COLLATE "C"` can't be kept drift-free;
  - anything touches methodology (what counts as a post, a duplicate, or evidence). Those need
    an ADR.
- **Build-time decisions explicitly left to you:**
  - exact module split inside `repositories/` (keep it minimal);
  - whether `Service` gets a `"cli"` literal;
  - the RQ 3 keyword for the job timeout (`timeout` vs `job_timeout`; verify);
  - how tests inject storage (prefer an `lru_cache`d `get_storage()` with an override). Record
    the choice in the commit message.
