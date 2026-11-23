# 0005 — Refuse to start in production with insecure secrets
Roadmap: M1-06 · Status: done (pending maintainer review) · Date: 2026-11-24
Branch: `feat/M1-06-secret-key-guard` (from `main`).

## Goal
The API, the worker and Alembic each refuse to start outside `development`/`test` if
`APP_SECRET_KEY` or the database password is a known placeholder. They print one clear
line to stderr that never contains the value and exit with code 1. Local setups keep working
with placeholders.

## Scope
- In:
  - A `Settings` validator that checks:
    - the secret key: placeholder or shorter than 32 characters;
    - the database password: a placeholder, parsed with `make_url`.
  - Errors never contain values (`hide_input_in_errors=True`).
  - A shared `load_settings_or_exit()`, called eagerly at startup by the API, the worker and
    `migrations/env.py`.
  - One placeholder constant. `.env.example` uses it, and the README explains how to generate a key.
  - A root test `conftest.py` that defaults `APP_ENV=test`.
  - Unit tests and subprocess smoke tests.
  - ADR 0004.
- Out (later slices):
  - `allowed_origins` checks;
  - rotating secrets and multiple keys (with auth, M4-01);
  - checking the S3 credentials (M2-06);
  - secret-manager or file-based secrets (`*_FILE`).

## Design

### Strict mode
`is_strict = app_env not in {"development", "test"}`. It's written as an allowlist, so a future
value such as `staging` is strict automatically. `app_env` is already
`Literal["development", "test", "production"]`, defaulting to `production` (ADR 0003), so today
strict mode equals production.

### Rules (`app/core/config.py`)
```python
PLACEHOLDER_SECRET = "change-me"
_PLACEHOLDERS = frozenset({"change-me", "replace-me", "changeme", "secret", "password"})
_DB_PLACEHOLDERS = _PLACEHOLDERS | {"campnet", "postgres"}
MIN_SECRET_KEY_LENGTH = 32
```
- **Normalisation.** `value.strip().casefold()` before comparing, so `" Change-Me\n"` counts as
  a placeholder. An empty or whitespace-only value counts as a placeholder.
- **Secret key.** It's insecure if any of these holds:
  - it is a placeholder;
  - `len(value) < 32`;
  - it has leading or trailing whitespace. The key is used as given, so a trailing newline from
    a mounted secret file would otherwise silently become part of the key.

  Length doesn't guarantee entropy (`"a" * 32` passes), so the error and README recommend
  `secrets.token_urlsafe(48)` (64 characters). This is documented, not enforced.
- **Database password.** `url = make_url(database_url)`. The candidates are `url.password` and
  `url.query.get("password")`, because libpq also honours `?password=` (open question 5):
  - It's insecure if any candidate is a placeholder (normalised as above). `make_url` decodes
    percent-encoding, so `change%2Dme` is caught.
  - A URL **without a password is allowed**. It's legitimate with `.pgpass`, certificate auth or
    a Unix-socket peer. `user:@host` gives `""`, which is rejected as a placeholder. Open
    question 1.
  - `make_url` raises `ArgumentError` for a malformed URL and `ValueError` for a bad port. The
    port error's message includes the port text. Both are caught (`except (ArgumentError,
    ValueError)`) and only set a flag. The custom error is raised *outside* the `except` block,
    so nothing is chained. The message is "DATABASE_URL is not a valid database URL", without
    the URL or the parser's text.
  - The code default `database_url` changes to `...campnet:change-me@...`, so the default also
    fails in strict mode.
- **Implementation.**
  - A single `@model_validator(mode="after")` collects every problem, then raises **one**
    `PydanticCustomError("insecure_settings", "<problems joined by '; '>")`.
  - The message names settings only, for example: `APP_SECRET_KEY is a placeholder or shorter
    than 32 characters; DATABASE_URL password is a known placeholder. Generate a key with:
    python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
  - `PydanticCustomError` keeps the message as is, without the `Value error,` prefix.
- **Development warning.**
  - In `development`, if either check would fail, raise `warnings.warn(..., InsecureSettingsWarning,
    stacklevel=2)` **once per process**, guarded by a module flag.
  - It goes through `warnings` rather than logging, because logging is configured *after*
    settings load.
  - `test` is silent.
- **No leaks.**
  - `model_config` adds `hide_input_in_errors=True`. That only cleans `str(exc)`.
  - `exc.errors()` and `exc.json()` still carry `input`. For a model-level error, `input` is the
    whole raw dict, including the plain-text secret and the full `DATABASE_URL` (the advisor
    verified this).
  - So our code only ever calls `exc.errors(include_input=False, include_context=False,
    include_url=False)`. ADR 0004 says never to log raw `errors()` or `json()` from `Settings`.
  - `app_secret_key` stays a `SecretStr`.

### `load_settings_or_exit()` (`app/core/config.py`)
```python
def load_settings_or_exit() -> Settings:
    try:
        return get_settings()
    except ValidationError as exc:
        message = format_errors(exc)
    except SettingsError as exc:  # e.g. ALLOWED_ORIGINS=notjson: names field + source only
        message = str(exc)
    print(f"campnet: invalid configuration: {message}", file=sys.stderr)
    raise SystemExit(1)
```
- `format_errors` builds on `exc.errors(include_input=False, include_context=False,
  include_url=False)`:
  - for each error it emits `"<FIELD>: <msg>"`, or just `"<msg>"` when `loc == ()`, which is
    what the model validator produces;
  - the parts are joined with `"; "`, and newlines are replaced, so the output is one line.
- `pydantic-settings` raises `SettingsError`, a `ValueError` and not a `ValidationError`, for
  complex fields it can't parse. Without catching it, that case would print a full traceback.
- Building the message outside the `except` blocks means `SystemExit` has no chained context,
  so no traceback is printed.
- `get_settings()` keeps its `lru_cache`. The successful result is cached; a failure isn't
  (verified).

### Eager loading at each entry point
| Process | Change |
|---|---|
| API (`app/main.py`) | Module level becomes `app = create_app(load_settings_or_exit())`. Uvicorn imports the module at startup, so a bad configuration fails before it binds the port: the advisor verified exit code 1, our stderr line only and no bind. The `create_app(settings=None)` fallback also goes through `load_settings_or_exit()`, so `uvicorn --factory` is guarded too. |
| Worker (`app/worker.py`) | `main()` calls `load_settings_or_exit()` first, before it connects to Redis. |
| Alembic (`migrations/env.py`) | It calls `load_settings_or_exit()` unconditionally at module level. `config.attributes["database_url"]` still overrides the URL for programmatic test runs, which already set `APP_ENV=test`. |

The Dockerfile has no `APP_ENV`, so a bare `docker run` image is strict. Compose uses `.env`,
which sets `development`.

### `.env.example` and README
- In `.env.example`:
  - `APP_SECRET_KEY=change-me` (it was `replace-me`);
  - `POSTGRES_PASSWORD=change-me`;
  - the password inside `DATABASE_URL` becomes `change-me` too;
  - a comment notes that the API, worker and Alembic refuse to start with these values unless
    `APP_ENV` is `development` or `test`.
- The README setup section gets one line on generating a key, plus a note that production
  refuses placeholders.

### CI and deployment note
- None of today's CI jobs runs with `APP_ENV=production`:
  - the unit job gets `APP_ENV=test` from the new root conftest;
  - the integration conftest already sets `test`;
  - the compose job only builds images.
- **Any future CI or deploy job that runs migrations or starts the app with
  `APP_ENV=production` needs a real `APP_SECRET_KEY` (≥32 chars) and a non-placeholder DB
  password**, provided as CI secrets. This is recorded in ADR 0004 and in the README.

### Test environment (`backend/tests/conftest.py`, new)
- It sets `os.environ["APP_ENV"] = "test"` at import time. It uses outright assignment, not
  `setdefault`, so an exported `APP_ENV=production` in the shell can't break collection. This
  runs before any test module imports `app.main`.
- Without it, `import app.main` in unit tests would now exit, because the unit CI job sets no
  `APP_ENV`.
- It also covers programmatic Alembic runs. The integration `test_settings` fixture calls
  `command.upgrade` *before* its own `setenv("APP_ENV", "test")`, so those runs rely on this
  root conftest.
- Existing tests that build `Settings(app_env="production")` (`test_logging.py`, `test_errors.py`)
  move to a typed helper, `tests/support/settings.py: strict_settings(**overrides)`. It passes
  `_env_file=None`, a generated key and a non-placeholder DB URL.

### Type checking
- Add `plugins = ["pydantic.mypy"]` to `[tool.mypy]`.
- Under strict mypy, `Settings(_env_file=None, ...)` fails with `[call-arg]`, and passing a
  `str` to a `SecretStr` field fails with `[arg-type]`. The advisor checked that the plugin
  fixes both.

### ADR 0004 — Production configuration guard
- Records:
  - the strict-mode allowlist;
  - the denylists plus the 32-character minimum (length ≠ entropy);
  - URLs without a password are allowed;
  - fail-fast behaviour at every entry point;
  - the CI and deployment requirement;
  - `development` and `test` are never for deployments. `test` disables the guard and, today,
    exposes `/api/docs`;
  - never log raw `ValidationError.errors()` or `.json()` from `Settings`.
- It extends ADR 0003 and doesn't edit it.

## Tests
Unit tests (`tests/unit/test_config.py`) build `Settings(_env_file=None, ...)`, and an autouse
fixture runs `monkeypatch.delenv` for every `APP_*`, `DATABASE_URL` and `REDIS_URL` variable.
It also resets the warn-once flag and calls `get_settings.cache_clear()`.

- **Secret key, strict mode (parametrized).** Each of these is rejected:
  - every placeholder;
  - `""`, `"   "`, `"\tchange-me\n"`;
  - uppercase (`"CHANGE-ME"`, `"Replace-Me"`);
  - a 31-character random string.

  A 32-character string and `token_urlsafe(48)` are accepted.
- **Secret key whitespace.** A valid 64-character key with a trailing `\n` or leading space is
  rejected in strict mode.
- **Database password, strict mode (parametrized).**
  - Rejected:
    - placeholder passwords, including uppercase variants and URL-encoded ones (`change%2Dme`);
    - `user:@host`, an empty password;
    - `?password=change-me` in the query string.
  - Accepted: a real password, and a URL with no password.
  - A malformed URL and a bad port (`host:abc`) are rejected without echoing the URL or the
    port text, and the error has no `__cause__` or `__context__`.
- **`.env.example` drift.** Load `../.env.example` with `APP_ENV` overridden to `production`. It
  must be rejected for both the key and the DB password.
- **All unset in strict mode.** `Settings(_env_file=None)` with no environment raises one error
  that names both `APP_SECRET_KEY` and `DATABASE_URL`.
- **Development.** Placeholders are accepted, and building `Settings` twice emits exactly one
  `InsecureSettingsWarning`.
- **Test.** Placeholders are accepted with no warning (`warnings.catch_warnings` plus
  `simplefilter("error")`).
- **No leaks.**
  - With a 20-character sentinel secret and a sentinel DB password, none of the following
    contains either sentinel or the URL:
    - `str(ValidationError)`;
    - `repr(format_errors(exc))`;
    - `repr(exc.errors(include_input=False, include_context=False, include_url=False))`;
    - `load_settings_or_exit()` stderr, captured with `capsys`.
  - The same check runs for a non-secret field error (bad `LOG_LEVEL` value).
- **`load_settings_or_exit`.**
  - It raises `SystemExit(1)`, and stderr is exactly one line starting with
    `campnet: invalid configuration:`.
  - It does the same for a `SettingsError` (`ALLOWED_ORIGINS=notjson`).
  - An error with empty `loc` has no leading `": "`.
- **Subprocess smoke tests** (unmarked tests under `tests/unit`, so they run with
  `-m "not integration"`; they need no services, because the failure happens before any
  connection):
  - each command runs with `env={"APP_ENV": "production", "PATH": ..., "PYTHONPATH": <backend>}`
    and `cwd` set to a temporary directory so no `.env` is picked up. `app` isn't installed
    (`[tool.uv] package = false`), hence `PYTHONPATH`:
    - `[sys.executable, "-c", "import app.main"]`;
    - `[sys.executable, "-m", "app.worker"]`;
    - `[sys.executable, "-m", "alembic", "-c", <backend>/alembic.ini, "current"]`;
  - each exits with code 1, its stderr contains `invalid configuration` and no `Traceback`.
  - A run in development with placeholders isn't covered here (connections would be needed).
    The existing suites cover it.
- **Regression.** The full unit and integration suites still pass, under strict mypy with the
  pydantic plugin.

## Risks / open questions
1. **Allow a database URL with no password in production?** Recommended: **yes**. Rejecting it
   would block `.pgpass` or certificate setups, and an empty-string password (`user:@host`) is
   still rejected as a placeholder.
2. **Denylist contents.** The list includes `campnet` and `postgres` as DB passwords: the old
   code default and the image default. `secret`, `password` and `changeme` are on both lists.
   Add or remove any?
3. **Merge order.** `main` doesn't have M1-05 yet, and M1-05 rewrites `worker.main()`. This
   slice's three-line change there will conflict trivially. Recommended: merge
   M1-04 → M1-05 → M1-06 in order, and rebase this branch onto `main` after M1-05 lands (a
   local rebase; the branch is unpublished).
4. **Uvicorn `--reload` (Compose dev).** On a startup exit, the reloader process keeps running
   and waits for file changes, instead of the container exiting. That only affects
   development, where the guard doesn't trip anyway. It will be checked in the Docker smoke test
   with `APP_ENV=production` set in a one-off `docker compose run`.

5. **A password in the query string (`?password=`)** counts for the denylist (included above;
   libpq honours it). Recommended: **yes**.
6. **Refuse `APP_ENV=test` outside pytest?** It's an undocumented bypass today. Recommended:
   **not in this slice**. ADR 0004 documents it, and a later hardening slice can add the check
   and gate `/api/docs` on strict mode rather than `== "production"`.
7. **Roadmap checkpoint edits** (CP-1..CP-4, M2-04a) are in the working tree, but they aren't
   M1-06. They'll go in their own commit, separate from the M1-06 code commit.

## Advisor review (plan)
- Verdict: **approve with changes**. All six must-fixes are applied above:
  - raw `errors()` leaks input;
  - empty `loc`;
  - the `make_url` `ValueError`;
  - `SettingsError`;
  - the mypy pydantic plugin;
  - `PYTHONPATH`/`sys.executable` in the subprocess tests.
- Also adopted from the should-consider list:
  - outright `APP_ENV=test`;
  - the `?password=` check;
  - the guarded `create_app` fallback;
  - the `.env.example` drift test;
  - strict rejection of surrounding whitespace;
  - the ADR notes.
- Verified by the advisor in the venv:
  - `PydanticCustomError` keeps the message exactly;
  - `make_url` decodes percent-encoding;
  - uvicorn exits 1 on `SystemExit` at import without binding the port;
  - `lru_cache` doesn't cache a failure;
  - the alembic CLI exits 1.

## Outcome
- Built as planned (see the deviations below).
- Checks: ruff and strict mypy are clean, and **193 tests pass** (unit + integration, host).
- Diff review by the advisor: approve with changes.
  - Must-fix: the Compose `worker-health` service (Redis-only, no `env_file`) fell back to
    placeholder defaults, so it would crash-loop in strict mode. The maintainer chose to give it
    `APP_SECRET_KEY` plus a password-less `DATABASE_URL`; this is recorded in ADR 0004.
  - The should-consider items were applied:
    - `tmp_path` instead of `backend/` as the working directory in tests;
    - a no-leak test with a real password;
    - unparseable URLs refused everywhere;
    - plugin flags;
    - `python3` wording.
- Docker check (2026-11-24):
  - the stack restarted on the new code and `/health/ready` and `/health/worker` are `ok`;
  - `worker-health` starts with no warning in development, and starts in a one-off
    `APP_ENV=production` run;
  - one-off production runs of `python -m app.worker`, `alembic current` and `uvicorn` with
    `APP_SECRET_KEY=change-me` each exit with code 1 and print exactly one line.

## Implementation notes (deviations from the plan)
- The test helper is `tests/support/settings.py: secure_settings(**overrides)`. It defaults to
  `app_env="production"` and is also used for dev and test app builds in `test_errors`.
  The plan called it `strict_settings`.
- An **unparseable `DATABASE_URL` is refused in every environment**. It fails later anyway, and
  a development warning saying "accepted" would mislead. The other checks stay strict-only.
- The mypy pydantic plugin runs with `init_forbid_extra` and `warn_required_dynamic_aliases`.
  `init_typed` stays off, because `SecretStr` fields take plain strings. This trade-off loosens
  constructor argument types for all models.
- The key hint uses `python3 -c` everywhere.
- Follow-up, not in this slice: `database_url` is a plain `str`, so `repr(settings)` includes the
  DB password. Never log the `Settings` object. Consider `SecretStr` or `repr=False` in a later
  hardening slice.

## Size estimate
About 90 lines of configuration and entry-point code, about 260 lines of tests, and about
60 lines of docs and ADR.
