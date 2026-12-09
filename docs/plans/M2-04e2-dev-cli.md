# M2-04e2 — Dev CLI: create a project and a data source

Status: **approved by the maintainer, 2026-11-25** (usage errors may echo the typed argument; the
Docker check is covered). Branch `feat/M2-04e2-dev-cli`, from
`main` (`5a57815`, M2-04e merged).
Part of [M2-implementation.md](M2-implementation.md), step 6. This is the CLI half of the split
made on 2026-11-25; the services are [M2-04e](M2-04e-dev-services.md). Most decisions below come
from the advisor review of the first combined draft (listed under "Carried to M2-04e2" in the
04e plan) and were accepted with the maintainer's "apply the findings".

## Goal
Create the two rows an import needs from the command line, without a database console, for the
CP-1 checkpoint and day-to-day development. The CLI parses arguments, calls the 04e services in
one transaction and prints one ID. All rules stay in the services.

## Decisions (accepted 2026-11-25)
1. **Create only; two commands.** `create-project` and `create-data-source`. `make-demo-dataset`
   is M2-04f and will add a third subcommand to this module.
2. **Development and test only.** The commands refuse `APP_ENV=production` (exit 1, one line)
   before opening any database session. ADR 0006 §6 says "dev CLI" but not that production is
   refused: this is new, and the umbrella step 6 text is updated to say so. M4's bootstrap
   relaxes it for the first real project.
3. **No logging setup, no `"cli"` service literal.** The umbrella plan said to configure logging
   with service `"worker"`. The commands print one line, and the services don't log;
   `configure_logging` writes JSON to stdout, which would mix with the printed ID. With no
   handler installed a stray warning goes to stderr through Python's last-resort handler.
4. **Exit codes: 0 success, 1 refused, 2 usage, 3 unexpected.** The umbrella plan said 0 and 1;
   argparse already uses 2.
5. **stdout is exactly the UUID and a newline, or empty.** stderr may carry
   `InsecureSettingsWarning` (development with the placeholder secrets of `.env.example`): that
   warning is useful, so the earlier "nothing on stderr" idea is relaxed.
6. **One line, no traceback, for unexpected errors**, with two fixed hints. ADR 0003 allows
   tracebacks only in development, and a database error's text holds SQL.

## Files
- `backend/app/cli.py` (new, about 110 lines): `main(argv=None) -> int`, `python -m app.cli`.
- `backend/tests/unit/test_cli.py` (new): no database.
- `backend/tests/integration/test_cli.py` (new): `committed_sessionmaker`, plus one subprocess.
- `README.md`: a "Dev CLI" block under Quick start.
- `docs/plans/M2-implementation.md` (step 6 text), `ROADMAP.md`: the notes and the tick.

No migration, no service change, no new dependency.

## Behavior

```
python -m app.cli create-project --slug S --name N --language bn
                                 [--timezone Asia/Dhaka] [--description D]
python -m app.cli create-data-source --project S --name N --adapter apify.facebook_posts
                                     [--description D]
```
In Docker: `docker compose exec backend python -m app.cli ...`.

`main(argv: Sequence[str] | None = None) -> int`, in this order:
1. Parse with argparse (`allow_abbrev=False`, subcommand required). argparse raises
   `SystemExit` for usage errors and `--help`; `main` catches it and **returns its code** (2, or
   0 for `--help`), so tests assert return values. A value that starts with `-` (a Bangla name
   or description can) has to be written `--name=-x`; the README says so.
2. `settings = load_settings_or_exit()` (a bad configuration exits 1 with one line, as for the
   API and worker).
3. `settings.is_strict` (production, and any environment ADR 0004 treats as strict) →
   stderr `campnet: this command is only for development
   and test environments`, return 1, **no session opened**.
4. `with get_sessionmaker().begin() as session:` call `create_project` or `create_data_source`
   and keep the new `id`. One transaction per command, so nothing is half-written.
5. **After the `with` block has exited (the commit succeeded)**, print the id to stdout and
   return 0. A failed commit therefore can't leave an ID on stdout.
6. `AppError` → stderr `campnet: <field>: <reason>` for each detail (for example
   `campnet: slug: use lowercase letters and digits, separated by single hyphens` or
   `campnet: project: already exists`), return 1. Fixed text only: the services never put the
   caller's value in a detail.
7. Any other `Exception` → stderr `campnet: unexpected error (<ExceptionType>)`, return 3, and
   two fixed hints chosen from the exception's type alone, never its text:
   `OperationalError` → `database unavailable`; a `ProgrammingError` whose `orig` is
   `psycopg.errors.UndefinedTable` → `database not migrated: run alembic upgrade head`.

`cli.py` **never imports `app.main`**: that module builds the app and installs the stdout JSON
log handler when imported, which would break stdout purity. `if __name__ == "__main__":
sys.exit(main())`.

Usage errors may echo what the user typed (argparse's `unrecognized arguments: ...`). That is the
person at the terminal reading their own command, not stored data; the commands themselves never
echo a value.

## Rules that must hold (AGENTS.md)
- Rule 1: tests use synthetic names; the README example uses `demo` / `Synthetic demo`.
- Rule 4: no UPDATE or DELETE; the grep check stays green.
- Rule 5: validation stays in the services; the CLI decides nothing.
- Rule 6: our own stdout and stderr carry IDs, field names, fixed reasons and exception type
  names only: no traceback, no SQL, no exception text. Two things are not ours: argparse usage
  errors echo what was typed (accepted), and the development settings warning prints a
  `file:line` prefix (see the review note below).
- Rule 7: no logging setup, no `--json`, no update or list commands, no import command (it needs
  storage, M2-06).

## Tests

Unit (`tests/unit/test_cli.py`, no database; a fake session factory where one is needed):
- No arguments, an unknown command, a missing required option and an abbreviation (`--slu`) all
  return 2 with a usage message on stderr; `--help` returns 0. `--name=-x` parses.
- **Production** returns 1 with the one-line message and stdout empty, and the session factory is
  never called (the fake fails the test if it is). `Settings.model_construct(app_env=...)` stands
  in for production settings, since real production settings need a 32-character key and a real
  database password (ADR 0004); `development` and `test` pass the guard.
- **A failed commit prints no ID:** a fake factory whose context manager raises
  `OperationalError` on exit gives return 3, stdout empty, stderr `unexpected error
  (OperationalError)` plus `database unavailable`.
- **Unexpected errors:** a service patched to raise `RuntimeError("secret-value")` gives return 3,
  stderr has `RuntimeError` and neither `secret-value` nor `Traceback`; a `ProgrammingError`
  wrapping `UndefinedTable("secret-value")` shows the migration hint and not the text.
- **Import hygiene:** a fresh interpreter (`python -c`) that imports `app.cli` has no
  `app.main` in `sys.modules`. A subprocess is used so other tests' imports can't hide a leak.

Integration (`tests/integration/test_cli.py`, `committed_sessionmaker`, `capsys`):
- `create-project` returns 0, stdout is exactly one UUID and `\n`, stderr is empty, and the row
  has the given slug, name, language, timezone and description (a Bangla name round-trips).
- `create-data-source --project S` prints a UUID; the row has `source_platform == "facebook"` and
  belongs to the project. A second command sees the first one's rows (they were committed).
- Refusals, each returning 1 with stdout empty, one stderr line starting `campnet: `, and a
  distinctive bad value (`Zq7-…`) absent from both streams: invalid slug, bad language, unknown
  timezone, duplicate project, duplicate data source, unknown project, unknown adapter, a NUL in
  a name. After a duplicate there is still exactly one row (a refused command leaves nothing).
- **The real entry point:** `python -m app.cli create-project ...` in a subprocess, with the test
  database in `DATABASE_URL` and `APP_ENV=development` with the placeholder `APP_SECRET_KEY`
  from `.env.example`: exit 0, **stdout is exactly the UUID**, whatever stderr carries (the
  settings warning is allowed). A second subprocess with a bad slug exits 1.

## Docker check
After the tests, run the real commands once in your dev stack with a synthetic project:
`docker compose exec backend python -m app.cli create-project --slug cli-smoke --name
"Synthetic smoke" --language bn`, then `create-data-source --project cli-smoke --name "Synthetic
source" --adapter apify.facebook_posts`, and report the output. This adds two synthetic rows to
your local dev database (nothing is deleted; `down -v` is never run). Approving this plan covers
it; say so if you'd rather I skip it.

## Out of scope
`make-demo-dataset` and the generator (M2-04f), an import command (storage, M2-06), list, update
and archive commands, users and memberships, the HTTP API, logging configuration.

## Size
About 110 lines of code and about 250 lines of tests (130 unit, 120 integration): **about 360**,
under the 400-line rule. README and plan updates are extra.

Built (before the review fixes): 126 lines of code and 352 of tests (210 unit, 142
integration), **about 480**, over the
estimate and the rule: the failure-path and mutation cases took more lines than planned.
Docker check ran 2026-11-25: `create-project` and `create-data-source` printed one UUID each (exit
0); a repeat printed `campnet: project: already exists` (exit 1); a bad slug printed its fixed
rule (exit 1). It added project `cli-smoke` and one data source to the dev database.

## Open questions for the maintainer (answered 2026-11-25)
Answer: 1 accept the echo.

1. **Usage errors echo the typed argument** (argparse default), as explained above. *Recommended:*
   accept. The alternative wraps the parser to print a fixed message, which costs about 15 lines
   and a worse experience for a dev tool.

## Done when
- `ruff format`, `ruff check`, `mypy` and the full suite pass.
- `grep -rn "update(\|UPDATE\|delete(" backend/app/services backend/app/repositories` still
  finds only the statement in `repositories/import_batches.py`.
- Mutation checks fail the relevant tests: print before the `with` block exits, drop the
  production guard, and import `app.main` from `cli.py`.
- The Docker check ran (or you skipped it) and `git status` shows no data files.
- The umbrella step 6 text records the production refusal, exit code 3, no logging setup and the
  `make-demo-dataset` move to M2-04f; the roadmap is ticked.

## Advisor review (2026-11-25) and what changed
Applied: docstring wording (the two non-ours outputs above); `settings.is_strict` instead of
`== "production"`; `_refusal` falls back to the message when a detail lacks `field`/`reason`;
tests for a bad configuration through `main`, a **real** unmigrated database (so the migration
hint is proven against SQLAlchemy and psycopg, not a hand-built exception), the data source's
`name` and `description`, and a production guard that fails if any session machinery is touched;
the subprocess drops `PYTHONWARNINGS` and `FORCE_COLOR`; the README says "refused when
`APP_ENV=production`"; stale step 6 lines in the umbrella plan are marked M2-04f/M2-07b.
Left for the maintainer: accept the size overrun, and whether the `file:line` prefix of the
development-only settings warning is acceptable (rule 6 covers API errors, health checks and logs;
the API already prints the same warning).
