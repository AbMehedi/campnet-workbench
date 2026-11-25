# M2-04e — Dev services: create a project and a data source

Status: **approved by the maintainer, 2026-11-25**, after the advisor review ("apply the
findings, approve, implement"). Branch `feat/M2-04e-dev-services`, from `main` (`4cf1f26`).
Part of [M2-implementation.md](M2-implementation.md), step 6. The first draft bundled the services
and the CLI (about 500 lines). The advisor found that two commits don't shrink a slice, so it is
**split for real**: this slice is the services (useful to the M4 API on their own); the CLI is
**M2-04e2** and gets its own plan. The generator stays M2-04f.

## Goal
The rules for creating a project and a data source live in services, with every input checked
before it reaches SQL, so the CLI (M2-04e2) and the M4 API reuse them. No HTTP, no CLI here.

## Decisions
1. **Create only.** There is no function that changes or deletes a project or data source, so ADR
   0006 §5 (platform and adapter immutable once batches exist) and plan 0003 (slug immutability)
   hold by absence. The change rules arrive with the M4 API.
2. **Reuse `AppError`, no new hierarchy.** `core/errors.py` already says `AppError` is "raised by
   services for expected failures", with a code, a fixed message, a status and field details,
   and the API envelope handles it. Services raise it:
   - invalid input → `VALIDATION_ERROR`, 422, `details=[{"location": None, "field": F,
     "reason": <fixed text>}]` (the shape `validation_details` already uses);
   - missing project → `NOT_FOUND`, 404;
   - duplicate → a **new** `ErrorCode.CONFLICT` (`MESSAGES`: "The request conflicts with
     existing data."), 409, with `code_for_status(409)` mapping to it.
   `services/imports.py` keeps its own job-level exceptions; they're not API errors.
3. **Language is checked for shape, timezone for existence.** No language-pack loader exists, so a
   tag must be a BCP 47-shaped string, accepted **as given** (`bn`, `bn-BD`, `BN`): later pack
   checks must compare case-insensitively. A timezone must be in `zoneinfo.available_timezones()`
   (an allowlist; `ZoneInfo(key)` on arbitrary text reads the filesystem and raises several error
   types). The image has the zone data (checked: `ZoneInfo("Asia/Dhaka")` loads in the backend
   container); `tzdata` is only a transitive dependency in `uv.lock`, which this plan records
   instead of changing.
4. **No actor yet.** The services take no user, so they are **not safe to expose** as they are:
   M4 must add a project-scoped permission check and make a non-member's lookup indistinguishable
   from a missing project. Projects created here have no membership rows and will be unreachable
   once M4 enforces membership; M4's bootstrap must grant one. `create_data_source` on an archived
   project is undecided (only `active` exists today); M4 decides.

## Files
- `backend/app/core/errors.py`: `ErrorCode.CONFLICT`, its message, the 409 mapping. Three lines.
- `backend/app/services/errors.py` (new, about 30 lines): `invalid(field, reason)`,
  `not_found(what)`, `conflict(what)`, each returning an `AppError`; and `clean_text`, the shared
  input check below.
- `backend/app/repositories/projects.py`, `data_sources.py` (new): `get_by_slug`, `add`.
  `repositories/_unique.py` (new): `add_if_unique(session, row, constraint) -> bool`.
- `backend/app/services/projects.py`, `data_sources.py` (new).
- `backend/tests/unit/test_errors.py`: the 409 mapping. `backend/tests/integration/
  test_dev_services.py` (new, `db_session`).
- `docs/plans/ROADMAP.md`, `M2-implementation.md`: renumber (04e services, 04e2 CLI) and tick.

No migration, no model change.

## Behavior

### `clean_text(value, field, *, max_len, blank=False)`
Applied to **every** text input, including `description`, `slug`, `adapter` and `project_slug`:
- must be `str`, at most `max_len` characters (code points, like `String(n)`);
- no `\x00` (psycopg raises `DataError`, not `IntegrityError`) and no lone surrogate (what Python
  produces from invalid UTF-8 in `argv`, and what cannot be encoded);
- not blank unless `blank=True`: `str.strip()` must leave something. Python's rule is the stricter
  of the two (it strips NBSP, U+0085 and the ideographic space; the database's `[^[:space:]]` is
  locale-dependent), so nothing passes here that the CHECK refuses.
Any failure → `invalid(field, reason)`. The reason is fixed text; it never contains the value.

### `create_project(session, *, slug, name, default_language, timezone=DEFAULT_TIMEZONE,
description="") -> Project`
Checks, in order, before any SQL:
- `slug`: `clean_text`, then `re.fullmatch` on the compiled `SLUG_PATTERN` (**not** `match`:
  with `^…$`, `match` accepts a trailing newline while Postgres `~` refuses it), at most 63; no
  case folding, so `My-Project` is refused, not lowercased;
- `name`: `clean_text`, at most 200, stored as given;
- `default_language`: `clean_text`, `re.fullmatch` of `[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*` (explicit
  ASCII classes: `\w`, `\d` and `isalnum` accept Bangla letters and digits), at most 35;
- `timezone`: at most 64 and in `available_timezones()` (computed once, cached);
- `description`: `clean_text`, blank allowed, no length limit.
Then `add_if_unique(session, project, "uq_projects_slug")`; `False` → `conflict("project")`.

### `create_data_source(session, *, project_slug, name, adapter, description="") -> DataSource`
- `project_slug`: `clean_text`; a string that is not slug-shaped is `not_found("project")`
  without a query; otherwise `get_by_slug`, missing → `not_found("project")`;
- `adapter`: `clean_text`, `get_adapter(adapter)`; `UnknownAdapterError` → `invalid("adapter")`.
  **The platform comes from the adapter's `source_platform`**; there is no parameter for it;
- `name` (at most 200) and `description` as above;
- `add_if_unique(session, source, "uq_data_sources_project_name")`; `False` → `conflict("data
  source")`. The same name in another project is fine.

### `add_if_unique`
Both `session.add(row)` and `session.flush()` happen **inside** `with session.begin_nested():`
(SQLAlchemy would also flush when the savepoint is released, but the flush stays explicit and
inside, so the error can never surface at the caller's commit). On `IntegrityError`, only
`isinstance(exc.orig, psycopg.errors.UniqueViolation)` with
`exc.orig.diag.constraint_name == constraint` returns `False` (raised `from None`, so no SQL text
is chained); **any other violation** (another unique, a CHECK, a foreign key) is re-raised
unchanged. `IntegrityError` has no `constraint_name`; it is on `orig.diag`
(`tests/integration/helpers.py` does the same). Constraint names: `uq_projects_slug` (naming
convention plus `unique=True`) and `uq_data_sources_project_name` (explicit), both confirmed in
the migrations. Services never commit.

## Rules that must hold (AGENTS.md)
- Rule 1: tests use synthetic names only.
- Rule 4: no UPDATE or DELETE; the grep check below stays green.
- Rule 5: the services validate; the CHECK and unique constraints are the second line.
- Rule 6: errors carry codes, field names and fixed reason text, never what the caller typed.
- Rule 7: no update functions, no language-pack loader, no CLI.

## Tests
Unit (`test_errors.py`): `code_for_status(409)` is `CONFLICT` and `CONFLICT` has a message.

Integration (`test_dev_services.py`, `db_session`). Every refusal asserts `code`, `status_code`,
the field in `details`, and that **nothing was inserted**.
- `create_project`: defaults (`Asia/Dhaka`, `active`, `""`); a name and description with Bangla
  combining marks, ZWJ, ZWNJ, emoji and Latin (`MIXED_TEXT`) round-trip byte for byte; an explicit
  timezone; boundaries accepted: a 63-character slug, a 200-character name, a 35-character tag.
- Slug refused: empty, `My-Project`, `a_b`, `-a`, `a-`, `a--b`, `a b`, 64 characters, `a\n`, a
  Bangla digit `১` (pinned, because a future edit to `[0-9]` or the language regex could let it
  through), a NUL, a lone surrogate.
- Name refused: empty, spaces only, NBSP and ideographic space only, 201 characters, NUL,
  lone surrogate. Description: NUL, lone surrogate.
- Language refused: empty, `b`, `bn_BD`, `123`, `bn\n`, `bn-`, a 9-character subtag, 36
  characters, Bangla letters. `BN` and `bn-BD` accepted as given.
- Timezone refused: empty, `Mars/Base`, `../etc/passwd`, `Asia/`, NUL.
- **No echo:** for each field, a distinctive bad value (`Zq7-secret…`, not a short word that the
  reason text could contain) appears in neither `str(exc)` nor `exc.details`.
- Duplicate slug → `CONFLICT`/409, the savepoint rolled back, the session still usable, exactly
  one project. A slug differing only in case is `VALIDATION_ERROR`, not a duplicate.
- `add_if_unique` re-raises other violations: a project with a blank name (a CHECK) and a project
  reusing an existing primary key (a unique violation of another constraint) both raise
  `IntegrityError`, not `False`, and the session stays usable.
- `create_data_source`: platform `facebook` from the adapter; unknown adapter and an
  adapter-shaped unregistered one → `invalid("adapter")`; unknown project, a non-slug-shaped
  `project_slug` and a NUL in it → `NOT_FOUND`/`VALIDATION_ERROR` as specified with no database
  error; blank name; duplicate name → `CONFLICT`; the same name in another project works;
  Bangla name and description round-trip.
- A batch built on the new data source passes `verify_batch_adapter`, so the rows are what
  `run_import` needs.

## Out of scope
The CLI (M2-04e2: commands, exit codes, production refusal, stdout and stderr rules), the
generator (M2-04f), update and archive operations, users and memberships, the HTTP API (M2-05b,
M4), the language-pack loader.

## Carried to M2-04e2 (advisor review, 2026-11-25)
- Print the new ID **after** the transaction's `with` block exits, so a failed commit can't leave
  an ID on stdout. `cli.py` never imports `app.main` (it builds the app and installs the stdout
  log handler at import); a unit test asserts `app.main` is not in `sys.modules` after
  `import app.cli`.
- **stdout is exactly the UUID.** stderr may carry `InsecureSettingsWarning` (development with
  placeholder secrets): the contract is relaxed, the warning is useful. Test with
  `APP_ENV=development` and placeholders, asserting only stdout. No logging setup: with no
  handler, a stray warning goes to stderr through Python's last-resort handler.
- Exit codes: 0 success, 1 refused (`AppError`, production), 2 usage, 3 unexpected. argparse
  raises `SystemExit(2)`, so `main` catches it and returns the code; `allow_abbrev=False`; a
  value starting with `-` needs `--name=-x`.
- Unexpected errors print `campnet: unexpected error (<ExceptionType>)`, no message, no
  traceback (ADR 0003 allows tracebacks only in development, and a database error's text holds
  SQL). Fixed hints: `OperationalError` → "database unavailable", `ProgrammingError` → "run
  `alembic upgrade head`".
- Refuse `APP_ENV=production`. The unit test needs real `Settings` in production (a non-placeholder
  key of 32+ characters and DB password, ADR 0004) and cleared caches. M4's bootstrap relaxes it.
- Record in the umbrella step 6 text: the production refusal, exit code 3, no logging setup (it
  said service `"worker"`), and the `make-demo-dataset` deferral.
- Docker check writes two synthetic rows to the dev database: ask first.

## Size
About 125 lines of code (errors 30, repositories 30, projects 35, data sources 30) and about 280
of tests: **about 400**, at the rule's limit, which is why the CLI is a separate slice.

Built: 219 lines of code including docstrings (errors 55, projects 64, data sources 47,
repositories 53) and 268 lines of tests, about 490 together; 76 new tests (the parametrized
refusals dominate the count). Over the estimate: docstrings and the explicit rule comments.

## Open questions
None left: the advisor's six maintainer questions were answered by the maintainer's
"apply the findings" (real split; accept language as given; fixed one-line errors; exit codes and
the production refusal; relax the stderr contract; record tzdata instead of declaring it).

## Done when
- `ruff format`, `ruff check`, `mypy` and the full suite pass.
- `grep -rn "update(\|UPDATE\|delete(" backend/app/services backend/app/repositories` still
  finds only the statement in `repositories/import_batches.py`.
- Mutation checks fail the relevant tests: `match` instead of `fullmatch`, the constraint-name
  comparison removed, and `\w` in the language regex. (Moving the flush out of the `with` block
  is not a mutation: SQLAlchemy flushes on savepoint release anyway.)
- The roadmap and umbrella plan are renumbered and ticked. Works in the local Docker stack: no
  migration, the stack is healthy.
