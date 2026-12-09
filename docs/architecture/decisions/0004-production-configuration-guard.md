# 4. Refuse to start with placeholder secrets outside development

Date: 2026-11-24
Status: Accepted
Extends: ADR 0003 (`APP_ENV` defaults to `production`)
Amended: 2026-12-10, ADR 0007 (real data in local development)

## Context
The code default for `APP_SECRET_KEY` was a public placeholder, and the code default for
`APP_ENV` is `production` (ADR 0003). So a deployment that forgot to set the key would run in
production mode with a secret anyone can read in this repository. The same applies to the
database password in `DATABASE_URL`. Nothing signs with the key yet; authentication arrives in
M4-01, so the guard is added before anything depends on the key.

## Decision
- **Strict mode** is every `APP_ENV` *except* `development` and `test` (an allowlist, so any
  future value such as `staging` is strict).
- **In strict mode, settings are rejected if:**
  - `APP_SECRET_KEY` is a placeholder (`change-me`, `replace-me`, `changeme`, `secret`,
    `password`, or empty or whitespace-only, compared case-insensitively after stripping);
  - it is shorter than 32 characters;
  - it has leading or trailing whitespace (a trailing newline from a secret file would otherwise
    become part of the key);
  - the database password is one of the same placeholders or `campnet` or `postgres`. This is
    the password in the URL's user info *or* in a `?password=` query parameter (libpq honours
    both), percent-decoded by SQLAlchemy's `make_url`;
  - `DATABASE_URL` can't be parsed.
- **Length is not entropy.** `"a" * 32` passes. Generate keys with
  `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
- **A `DATABASE_URL` without a password is allowed**, for `.pgpass`, certificate auth or socket
  peer auth. An empty password (`user:@host`) is rejected.
- **Fail fast at every entry point.** The API (at import, and through `create_app()`), the
  worker (`python -m app.worker`) and Alembic (`migrations/env.py`) load settings eagerly through
  `load_settings_or_exit()`. On invalid configuration they print one line to stderr
  (`campnet: invalid configuration: ...`) and exit with code 1, with no traceback.
- **No values in errors.**
  - Messages name settings, never their values.
  - `Settings` sets `hide_input_in_errors=True`. That only cleans `str(ValidationError)`:
    `errors()` and `json()` still carry the raw input, including the plain-text secret and the
    full URL.
  - **Never log or print raw `errors()`/`json()` from `Settings`.** Use
    `format_validation_errors()`.
- **`development`** accepts placeholders with one `InsecureSettingsWarning` per process.
  **`test`** accepts them silently.

## Consequences
- `development` and `test` are **never for deployments**. Both disable this guard. Real data is
  allowed only in the maintainer's local development stack, with real secrets (ADR 0007).
  `test` also exposes `/api/docs` today (docs are gated on `== "production"`). A later hardening
  slice may refuse `test` outside pytest and gate docs on strict mode.
- Any CI or deploy job that starts the app or runs migrations with `APP_ENV=production` (or any
  strict value) must provide a real `APP_SECRET_KEY` (≥ 32 characters) and a non-placeholder
  database password, for example as CI secrets. Today's CI jobs use `APP_ENV=test` or only
  build images.
- A bare `docker run` of the backend image, which has no `APP_ENV`, refuses to start until real
  secrets are provided.
- Every process that loads `Settings` needs real secrets in strict mode. That includes the
  Compose `worker-health` service, which needs Redis only. It gets `APP_SECRET_KEY` and a
  password-less `DATABASE_URL` it never connects to, so it still holds no DB or S3 credentials.
- Rotating secrets, `allowed_origins` checks and S3 credential checks are deferred.
