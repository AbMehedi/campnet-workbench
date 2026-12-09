"""Application configuration, loaded from environment variables (see .env.example).

Outside ``development``/``test``, placeholder secrets are refused (ADR 0004). Entry points load
settings through ``load_settings_or_exit()`` so a bad configuration stops the process with one
line on stderr that never contains a configured value.
"""

import sys
import warnings
from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, ValidationError, model_validator
from pydantic_core import PydanticCustomError
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

PLACEHOLDER_SECRET = "change-me"  # noqa: S105 - the public placeholder that strict mode refuses
# Compared after strip() + casefold(). The empty string covers blank/whitespace-only values.
SECRET_PLACEHOLDERS = frozenset(
    {"", PLACEHOLDER_SECRET, "replace-me", "changeme", "secret", "password"}
)
# Plus the old code default and the postgres image default.
DATABASE_PASSWORD_PLACEHOLDERS = SECRET_PLACEHOLDERS | {"campnet", "postgres"}
MIN_SECRET_KEY_LENGTH = 32  # length is not entropy: generate keys, don't type them
# Allowlist, so any future environment (e.g. "staging") is strict by default.
RELAXED_ENVS = frozenset({"development", "test"})

GENERATE_KEY_HINT = (
    'Generate a key with: python3 -c "import secrets; print(secrets.token_urlsafe(48))"'
)


INVALID_DATABASE_URL = "DATABASE_URL is not a valid database URL"


class InsecureSettingsWarning(UserWarning):
    """Placeholder secrets accepted because ``APP_ENV=development``."""


_insecure_warning_emitted = False


def _is_placeholder(value: str, placeholders: frozenset[str]) -> bool:
    return value.strip().casefold() in placeholders


def _secret_key_problem(key: str) -> str | None:
    if (
        _is_placeholder(key, SECRET_PLACEHOLDERS)
        or len(key) < MIN_SECRET_KEY_LENGTH
        or key != key.strip()
    ):
        return (
            f"APP_SECRET_KEY is a placeholder, shorter than {MIN_SECRET_KEY_LENGTH} characters, "
            "or has surrounding whitespace"
        )
    return None


def _database_password_problem(database_url: str) -> str | None:
    candidates: list[str] = []
    try:
        url = make_url(database_url)
        if url.password is not None:
            candidates.append(str(url.password))
        query_password = url.query.get("password")  # libpq also honours ?password=
        if isinstance(query_password, str):
            candidates.append(query_password)
        elif query_password is not None:
            candidates.extend(query_password)
    except ArgumentError, ValueError:  # ValueError: e.g. a bad port; its text echoes the URL
        return INVALID_DATABASE_URL
    # No password at all is allowed: .pgpass, certificate auth or a socket peer.
    if any(_is_placeholder(p, DATABASE_PASSWORD_PLACEHOLDERS) for p in candidates):
        return "DATABASE_URL password is a known placeholder"
    return None


class Settings(BaseSettings):
    # hide_input_in_errors only cleans str(ValidationError); errors()/json() still carry the
    # input, so never log those raw (ADR 0004). Use format_validation_errors().
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    # Default to the safest mode; local setups opt into development via .env (ADR 0003).
    app_env: Literal["development", "test", "production"] = "production"
    app_secret_key: SecretStr = SecretStr(PLACEHOLDER_SECRET)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    database_url: str = f"postgresql+psycopg://campnet:{PLACEHOLDER_SECRET}@localhost:5432/campnet"
    redis_url: str = "redis://localhost:6379/0"

    storage_backend: Literal["local", "s3-compatible"] = "local"
    local_media_root: Path = Path("./var/media")
    s3_endpoint_url: str | None = None
    s3_bucket: str | None = None
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None

    ocr_default_adapter: str = "tesseract"
    max_upload_bytes: int = 50 * 1024 * 1024

    allowed_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    @property
    def is_strict(self) -> bool:
        return self.app_env not in RELAXED_ENVS

    @model_validator(mode="after")
    def _refuse_placeholder_secrets(self) -> Self:
        key_problem = _secret_key_problem(self.app_secret_key.get_secret_value())
        problems = [p for p in (key_problem, _database_password_problem(self.database_url)) if p]
        if not problems:
            return self
        # An unparseable URL fails later in every environment, so refuse it everywhere.
        if not self.is_strict and INVALID_DATABASE_URL in problems:
            raise PydanticCustomError("insecure_settings", INVALID_DATABASE_URL)
        message = "; ".join(problems)
        if self.is_strict:
            if key_problem:
                message = f"{message}. {GENERATE_KEY_HINT}"
            # Message names settings only, never values; raised outside any except block.
            raise PydanticCustomError("insecure_settings", message)
        if self.app_env == "development":
            _warn_insecure_once(message)
        return self


def _warn_insecure_once(message: str) -> None:
    # warnings, not logging: settings load before logging is configured.
    global _insecure_warning_emitted
    if _insecure_warning_emitted:
        return
    _insecure_warning_emitted = True
    warnings.warn(
        f"{message}. Accepted only because APP_ENV=development; never use it for deployments, "
        "and set real secrets before loading real data (ADR 0007).",
        InsecureSettingsWarning,
        stacklevel=2,
    )


def _one_line(text: str) -> str:
    return " ".join(text.split())


def format_validation_errors(exc: ValidationError) -> str:
    """One line naming fields and problems; never includes the offending input values."""
    parts = []
    for error in exc.errors(include_input=False, include_context=False, include_url=False):
        field = ".".join(str(part) for part in error["loc"]).upper()
        parts.append(f"{field}: {error['msg']}" if field else error["msg"])
    return _one_line("; ".join(parts))


@lru_cache
def get_settings() -> Settings:
    return Settings()


def load_settings_or_exit() -> Settings:
    """Settings for a process entry point: on invalid configuration, print one line and exit 1."""
    try:
        return get_settings()
    except ValidationError as exc:
        message = format_validation_errors(exc)
    except SettingsError as exc:  # unparseable complex field; names field + source, not value
        message = _one_line(str(exc))
    print(f"campnet: invalid configuration: {message}", file=sys.stderr)
    raise SystemExit(1)
