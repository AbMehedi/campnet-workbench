# M2-04e2 — Dev CLI: create a project and a data source
Roadmap: M2-04e2 · Status: done (approved by the maintainer, 2026-12-09) · Date: 2026-12-09

Branch `feat/M2-04e2-dev-cli`, from `main` (`595eb1f`). Part of
[M2-implementation.md](M2-implementation.md), step 6. Builds on the services from
[M2-04e](M2-04e-dev-services.md) and follows its "Carried to M2-04e2" list, which the maintainer
approved on 2026-11-25. The demo dataset generator (`make-demo-dataset`) is M2-04f.

## Goal
A developer can create a project and a data source from a terminal, for example
`docker compose exec backend python -m app.cli create-project --slug demo --name Demo --language bn`,
so CP-1 can import a file into them. The CLI only parses, calls the M2-04e services, commits and
prints; every rule stays in the services.

## Scope
- In: `backend/app/cli.py` with `create-project` and `create-data-source`; refusal outside
  `development`/`test`; exit codes; stdout/stderr rules.
- Out (later slices): `make-demo-dataset` (M2-04f); update, archive, delete or list commands;
  users and memberships (M4); any HTTP endpoint (M2-05b); logging setup (see decision 4).

## Decisions
From M2-04e's carried list (approved 2026-11-25), confirmed by the maintainer on 2026-12-09:
1. **Development and test only.** Refused when `settings.is_strict` (the allowlist in
   `config.py`: anything other than `development`/`test`, so a future `staging` is refused too).
   Matches M2 decision D1: creation paths are dev/test-only until M4 brings users, permissions
   and a bootstrap that grants membership. Real data must not be used in `development` either
   (ADR 0003/0004), so this CLI is for synthetic data only. M4's bootstrap relaxes this.
2. **Exit codes:** `0` done; `1` refused (`AppError`, or a strict environment); `2` usage (argparse's
   `SystemExit(2)` is caught and **returned** by `main`); `3` unexpected error.
3. **stdout is exactly the UUID and a newline**, printed only after the session's `with` block has
   exited (so a failed commit or close can't leave an ID on stdout). stderr may also carry
   `InsecureSettingsWarning` in development with placeholder secrets: that is fine.
4. **No logging setup.** `cli.py` does not call `configure_logging` and never imports `app.main`
   (importing it builds the app and installs the stdout log handler). A stray warning reaches
   stderr through Python's last-resort handler. No change to `core/logging.py`. (This replaces the
   umbrella plan's "logging with service `worker`".)
5. **Unexpected errors** print `campnet: unexpected error (<ExceptionType>)` plus a fixed hint for
   two types, never the exception text and never a traceback (ADR 0003 allows tracebacks only in
   development, and a database error's text holds SQL and the URL):
   - `OperationalError` → `: database unavailable`;
   - `ProgrammingError` → `: run alembic upgrade head` (the likely first failure on a new stack).

## Design

### `backend/app/cli.py` (new, about 110 lines)
- `main(argv: Sequence[str] | None = None) -> int`; `if __name__ == "__main__": raise
  SystemExit(main())`.
- argparse: `prog="python -m app.cli"`, `allow_abbrev=False`, required subcommands:
  - `create-project --slug S --name N --language L [--timezone TZ] [--description D]`
    → `create_project(session, slug=, name=, default_language=, timezone=, description=)`.
    Defaults: the service's `DEFAULT_TIMEZONE`, and `""`.
  - `create-data-source --project SLUG --name N --adapter A [--description D]`
    → `create_data_source(session, project_slug=, name=, adapter=, description=)`. No platform
    option: it comes from the adapter.
  - A value starting with `-` must be written `--name=-x` (argparse's rule; documented in `--help`).
- Order:
  1. parse args: a usage error or `--help` returns argparse's code (2 or 0) with no settings or
     database access;
  2. `load_settings_or_exit()` (bad configuration: one line, exit 1; existing behavior);
  3. strict environment → `campnet: the dev CLI runs only with APP_ENV=development or test`, 1;
  4. `with get_sessionmaker()() as session:` call the service, keep `str(obj.id)`,
     `session.commit()`;
  5. after the `with` exits: print the id, return 0.
- One `try` covers steps 4 and 5's `with` (call, commit, close):
  - `AppError` → `campnet: <CODE>: <message>` and then `: <flag>: <reason>` for each entry in
    `details`, on one line; return 1. Message and reasons are the services' fixed text, so the
    typed value is never printed. A `VALIDATION_ERROR` field is shown as the option the user
    typed: `default_language` → `--language`, `project` → `--project`, other fields →
    `--<field>`. `NOT_FOUND`/`CONFLICT` details name a thing, not an input, so they are printed
    as given (`project: already exists`, `data source: already exists`).
  - any other `Exception` → the decision 5 line; return 3.
- argparse's own usage errors repeat an unknown argument back to the user. That is their own input
  in their own terminal, so it is left as is.

### Docs
- `docs/plans/ROADMAP.md`: tick M2-04e2.
- `docs/plans/M2-implementation.md` step 6: record the strict-environment refusal, the exit codes
  including 3, no logging setup (replacing service `"worker"`), and the `make-demo-dataset`
  deferral to M2-04f; tick the checklist item.

No migration, no model change.

## Tests
- **Unit** (`tests/unit/test_cli.py`, no database):
  - `main([])`, an unknown command, and a missing required option **return** 2; `--help` returns
    0; `load_settings_or_exit` and `get_sessionmaker` are monkeypatched to fail if called;
  - real `Settings` with `APP_ENV=production`, a generated key of 32+ characters and a
    non-placeholder DB password (ADR 0004), caches cleared → returns 1, the refusal line on stderr,
    empty stdout, `get_sessionmaker` never called;
  - `import app.cli` in a fresh interpreter (`subprocess`, `python -I`-style clean `sys.modules`)
    does not import `app.main`.
- **Integration** (`tests/integration/test_cli.py`, `committed_sessionmaker`, `capsys`). The CLI
  uses the cached `get_sessionmaker()`, which `test_settings` already points at the throwaway
  database; the failure tests patch `app.cli.get_sessionmaker` with `monkeypatch` (restored
  automatically).
  - `create-project` returns 0; stdout is exactly a UUID and a newline; a new session finds the
    row by that id (it committed); timezone `Asia/Dhaka` by default; `--timezone` and
    `--description` pass through; a name and description in `MIXED_TEXT` (Bangla combining marks,
    ZWJ, ZWNJ, emoji, Latin) round-trip;
  - `create-data-source` returns 0 with the id; platform `facebook`; `MIXED_TEXT` name and
    description round-trip;
  - `--name=-x` works;
  - with `APP_ENV=development` and placeholder secrets: stdout is still exactly the UUID (stderr is
    not checked);
  - duplicate slug → 1, `CONFLICT` on stderr, empty stdout, still one project; duplicate data
    source name in one project → 1, `CONFLICT`;
  - invalid slug → 1, `VALIDATION_ERROR` and `--slug`; invalid language → `--language`; a
    distinctive value (`Zq7-secret-…`) appears in neither stderr nor stdout;
  - a lone surrogate (`"\udcff"`, what invalid UTF-8 in argv becomes) in `--name` → 1,
    `VALIDATION_ERROR`, no encoding crash;
  - unknown adapter → 1, `--adapter`; unknown project → 1, `NOT_FOUND`;
  - database unreachable (sessionmaker bound to `127.0.0.1:1`, password `Zq7pw…`) → 3, exactly
    `campnet: unexpected error (OperationalError): database unavailable`; neither the password nor
    the host is printed;
  - `Session.commit` patched to raise `OperationalError` → 3 and **empty stdout**;
  - a database without the tables (a fresh unmigrated test database from `make_database`) → 3
    with the `alembic upgrade head` hint.
- **Manual (Docker), only after asking the maintainer:** it writes two synthetic rows to the dev
  database, and there is no delete command (by design). `docker compose exec backend python -m
  app.cli create-project …` and `create-data-source …` print two UUIDs; repeating them exits 1
  with `CONFLICT`.
- Research checks (design §10.2): Unicode round-trip; no value echo in errors.

## Risks / open questions
- Projects created now have no members; M4's bootstrap must grant one (M2-04e decision 4).
- The CLI can't be used for real data, on purpose (decision 1). Creating projects for real data
  arrives with M4.

## Outcome (2026-12-09)
- Built as planned: `backend/app/cli.py` (147 lines with docstrings), 11 unit and 16 integration
  test cases (about 400 lines). No migration, no model change, no change to `core/`.
- Found by the tests: `allow_abbrev=False` on the top-level parser does not reach subcommands;
  each subparser sets it too (`--sl` for `--slug` is a usage error).
- Advisor diff review: approve with changes. Applied: the refusal wording above
  (`NOT_FOUND`/`CONFLICT` name the thing, validation errors name the option), a test for the
  `--project` mapping, a scoped `monkeypatch.context()` for the failed commit, and `python -I`
  with an explicit path for the `app.main` import check. Accepted as is: `KeyboardInterrupt` or a
  broken pipe on the final print still shows Python's traceback (a dev-only tool).
- Checks run in the test container (`docker compose --profile test run backend-test`): ruff
  format and check, mypy, 729 passed, 1 skipped (`.env.example` is not in the container).
- Manual Docker check: run by the maintainer on 2026-12-09 in the dev stack. `create-project` and
  `create-data-source` each printed one UUID; repeating `create-project` printed the one-line
  `CONFLICT` refusal. (Recorded on the M2-04g branch.)
