---
name: campnet-conventions
description: House rules and design map for CampNet Workbench code — what the design doc (DEVELOPER_DOCUMENTATION.md) asks for and how this repo already implements it (models, migrations, services, errors, tests, Unicode, privacy). Use whenever writing, changing or reviewing backend code, models, Alembic migrations, services, repositories, worker jobs or tests in this repo, or when answering "how should X be done here" / "what does the design say about X". Complements /feature (the workflow); this skill is the reference.
---

# CampNet conventions — design intent and house patterns

`AGENTS.md` holds the non-negotiable rules; this skill does not repeat them, it shows **how** they
are met in code. When a pattern here and the code disagree, the code (and its plan/ADR) wins;
say so and suggest fixing this file.

## 1. Where design intent lives

The design doc is **private**: `docs/private/DEVELOPER_DOCUMENTATION.md` (git-ignored, v0.1).
Read only the sections you need and cite them as "design §N" — never copy passages into tracked
files. If you find a copy anywhere else (e.g. `docs/architecture/`), it is not ignored there:
warn the maintainer before any `git add`.

| Need | Design § | Repo authority (wins over the design) |
|---|---|---|
| Users/roles, scope, out-of-scope | §1.4, §2.3–2.4 | `docs/plans/ROADMAP.md` |
| Workflows: ingest, normalize, media, OCR, tasks, evidence, review, export | §4.1–4.9 | ADR 0006 (ingestion), plan files |
| Entities, integrity rules, suggested fields | §5.1–5.3 | `backend/app/models/`, migrations |
| API conventions, endpoints, error envelope | §6.1–6.5 | `app/core/errors.py` |
| Language packs, Unicode, OCR adapter | §7 | `configs/languages/bn.yaml` |
| Layering | §8.1 | `AGENTS.md` table |
| Tests: layers and the 11 research checks | §10.1–10.2 | `backend/tests/` |
| Security, privacy, audit, backup | §11 | ADR 0003, 0004 |
| Provenance and export manifest | §12 | (M5) |
| Logs, health, jobs | §14 | `app/core/logging.py`, `app/processing/` |
| Milestones, definition of done, open decisions | §17–19 | ROADMAP, ADR 0001 list |

Design §19 items are **open until an ADR closes them** (annotation protocol, codebook, offsets,
annotator count, review roles, storage provider, OCR engine, auth model, export schema, license,
deployment boundary). Never pick one in code; ask the maintainer.

## 2. Methodology guardrails (design §1.1, §2.2, §4.5–4.8)

Flag, don't implement, anything that:
- merges independent annotators' submissions before review;
- turns a coordination indicator (similarity, timing, repetition) into a conclusion, or stores it
  with technique labels;
- attaches *No Technique* to a span/region (proposed: an annotation-level decision; unconfirmed);
- hardcodes label display text or Bangla assumptions instead of codebook/language-pack ids;
- normalizes or rewrites text that saved offsets point into;
- lets the frontend decide workflow state or permissions.

## 3. Data model patterns

- **Base and names:** `app/db/base.py` naming convention (`uq_%(table)s_%(col0)s`, `ck_…`,
  `fk_…`, `pk_…`, `ix_…`). Import every model in `app/models/__init__.py` (autogenerate).
- **Columns:** `uuid_pk()` (UUIDv7, app default + `uuidv7()` server default),
  `created_at_column()`, `updated_at_column()` from `app/models/mixins.py`; all `timestamptz`.
- **CHECKs:** `not_blank(col)` and `one_of(col, Enum)` in models.
- **Collation (ADR 0005):** identifiers, keys, hashes, platform/adapter ids, author refs use
  `String(n, collation="C")` / `CHAR(64, collation="C")`. Human text keeps the DB default.
- **Project scoping (ADR 0006 §4):** child rows carry `project_id` and reference the parent by a
  **composite FK** to the parent's `(id, project_id)` (plus a `uq_<parent>_id_project…`
  constraint on the parent), so a row can never point into another project.
- **Immutability (rule 4, ADR 0006 §2):** append-only tables (`raw_records`, `posts`; later OCR
  runs, submitted annotations) get a `BEFORE UPDATE OR DELETE` trigger calling
  `campnet_reject_modification()` (SQLSTATE `55000`); no `updated_at`. Corrections are new rows.
  The trigger guards against bugs, not privileges.
- **Media/OCR/evidence (design §4.3, §4.6, §5.3):** storage keys generated internally, never
  from filenames; image geometry normalized 0–1 plus source width/height; text spans are code
  point offsets into one immutable `text_revision`.

## 4. Migrations

- `uv run alembic revision --autogenerate -m "<slug>"`, then **read and fix** the file. The
  docstring says which plan/roadmap item it belongs to and anything a reviewer must know.
- CHECK values are **literals** — never import app enums into a migration.
- Match model collation, nullability and `server_default`s exactly; the drift test
  (`tests/integration/test_migrations.py`) round-trips and compares with the models.
- Triggers/functions: create in `upgrade`, drop in `downgrade`; a migration that reuses
  `campnet_reject_modification()` must not drop it (owned by `3b14d2b19efc`).
- Backfilling an append-only table means disabling and re-enabling its trigger in the same
  transaction, called out in the docstring (ADR 0006 §2).
- Prefer backward-compatible steps (design §13.3): add nullable → deploy → backfill → enforce.

## 5. Services, repositories, errors

- Routes are HTTP only; **services** hold rules and **never commit** (except job runners that
  own their transactions, e.g. `run_import`, documented as such); **repositories** hold queries.
- Expected failures raise `AppError` via `app/services/errors.py`: `invalid(field, reason)` →
  422 `VALIDATION_ERROR`, `not_found(what)` → 404, `conflict(what)` → 409. Reasons are fixed
  text; **never echo the caller's value** (rule 6).
- Every text input goes through `clean_text(value, field, max_len=…, blank=…)` (no NUL, no lone
  surrogates, length in code points, `str.strip()` blank test) before SQL.
- Regexes: `re.fullmatch`, never `match` with `^…$` (trailing newline). Use explicit ASCII
  classes (`[A-Za-z0-9]`): `\w`, `\d`, `isalnum` accept Bangla letters and digits.
- Uniqueness: `repositories/_unique.add_if_unique(session, row, "<constraint>")` (savepoint +
  flush inside; only the named `UniqueViolation` returns False, everything else re-raises).
- Not-yet-authorized services (pre-M4) must say so in their docstring; M4 adds project-scoped
  checks where a non-member's lookup looks the same as "not found".

## 6. Jobs and worker (design §3.3, §14.3; ADR 0006 §7)

Jobs are idempotent on retry (no duplicate posts, media links or annotations), use guarded
conditional state transitions, heartbeat, and record sanitized error codes. Outside
development, logs carry `code`, `exc_type`, `request_id`/`job_id` — never `str(exc)`, payloads or
post text (ADR 0003).

## 7. Tests

- Unit tests in `tests/unit/` need no services; everything in `tests/integration/` is
  auto-marked `integration` (Postgres + Redis, see `tests/integration/README.md`).
- Fixtures: `db_session` (rolled back; commits become savepoints), `committed_sessionmaker`
  (real commits, tables truncated after), `api_client`, `project`/`source`/`batch`; helpers in
  `tests/integration/helpers.py` and `tests/support/`.
- Negative DB tests assert **SQLSTATE and constraint name**, so a test can't pass on the wrong
  error. Refusals assert `code`, `status_code`, the `details` field, and that nothing was written.
- Unicode: use `MIXED_TEXT` from `tests/support/apify_records.py` (Bangla combining marks, ZWJ,
  ZWNJ, emoji, Latin) and assert byte-for-byte round-trips. Pin Bangla digits (`১`) where a
  regex could drift.
- Synthetic data only (rule 1); fixtures under `backend/tests/fixtures/`, checked by the guard in
  `tests/unit/test_apify_fixtures.py`.
- Map each slice to the design §10.2 checks it touches (raw unchanged, duplicate policy, media
  order, OCR vs correction, offsets per revision, region bounds, cross-project access,
  independent annotations, history preserved, manifest versions, no real data in CI).

## 8. Before you call it done

Run the checks in `AGENTS.md`, walk design §18 / the AGENTS definition of done, and grep the
diff for leaks: `str(exc)`, f-strings with user values in errors or logs, payload/post text in
log calls, paths or storage keys in responses.
