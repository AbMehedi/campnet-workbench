"""Production guard for secrets (plan 0005, ADR 0004)."""

import os
import secrets
import subprocess
import sys
import warnings
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core import config
from app.core.config import (
    PLACEHOLDER_SECRET,
    InsecureSettingsWarning,
    Settings,
    format_validation_errors,
    get_settings,
    load_settings_or_exit,
)

BACKEND_DIR = Path(__file__).parents[2]
ENV_EXAMPLE = BACKEND_DIR.parent / ".env.example"

GOOD_KEY = secrets.token_urlsafe(48)
GOOD_URL = "postgresql+psycopg://campnet:synthetic-test-password@localhost:5432/campnet"
# Synthetic sentinels: must never appear in any error output.
SENTINEL_KEY = "SENTINELkey-0123456789"  # 22 chars → too short
SENTINEL_HOST = "sentinel-host-q7w8e9"
SENTINEL_PASSWORD = "SentinelPw-x1y2z3"  # noqa: S105 - synthetic sentinel

_ENV_VARS = ("APP_ENV", "APP_SECRET_KEY", "LOG_LEVEL", "DATABASE_URL", "REDIS_URL")


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in _ENV_VARS + ("ALLOWED_ORIGINS",):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "_insecure_warning_emitted", False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _strict(**values: str) -> Settings:
    merged = {"app_env": "production", "app_secret_key": GOOD_KEY, "database_url": GOOD_URL}
    merged.update(values)
    return Settings(_env_file=None, **merged)  # type: ignore[arg-type]


def _db_url(password: str | None, query: str = "") -> str:
    auth = "campnet" if password is None else f"campnet:{password}"
    return f"postgresql+psycopg://{auth}@localhost:5432/campnet{query}"


# --- APP_SECRET_KEY ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        PLACEHOLDER_SECRET,
        "replace-me",
        "changeme",
        "secret",
        "password",
        "",
        "   ",
        "\tchange-me\n",
        "CHANGE-ME",
        "Replace-Me",
        "a" * 31,
        GOOD_KEY + "\n",
        " " + GOOD_KEY,
    ],
)
def test_strict_mode_rejects_insecure_secret_key(key: str) -> None:
    with pytest.raises(ValidationError) as info:
        _strict(app_secret_key=key)
    [error] = info.value.errors(include_input=False)
    assert error["type"] == "insecure_settings"
    assert "APP_SECRET_KEY" in error["msg"]
    assert "token_urlsafe(48)" in error["msg"]


@pytest.mark.parametrize("key", ["a" * 32, GOOD_KEY])
def test_strict_mode_accepts_long_enough_key(key: str) -> None:
    assert _strict(app_secret_key=key).app_secret_key.get_secret_value() == key


# --- DATABASE_URL password --------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        _db_url("change-me"),
        _db_url("CHANGE-ME"),
        _db_url("change%2Dme"),  # percent-encoded; make_url decodes it
        _db_url("replace-me"),
        _db_url("campnet"),
        _db_url("Postgres"),
        _db_url(""),  # user:@host → empty password
        _db_url(None, "?password=change-me"),  # libpq honours a query-string password
        _db_url("synthetic-test-password", "?password=campnet"),
    ],
)
def test_strict_mode_rejects_placeholder_database_password(url: str) -> None:
    with pytest.raises(ValidationError) as info:
        _strict(database_url=url)
    [error] = info.value.errors(include_input=False)
    assert error["msg"].startswith("DATABASE_URL password is a known placeholder")
    assert "token_urlsafe" not in error["msg"]  # key hint only when the key is the problem


@pytest.mark.parametrize("url", [GOOD_URL, _db_url(None)])  # no password: .pgpass/cert auth
def test_strict_mode_accepts_real_or_absent_database_password(url: str) -> None:
    assert _strict(database_url=url).database_url == url


@pytest.mark.parametrize(
    "url",
    [f"not a url {SENTINEL_HOST}", f"postgresql://u:pw@{SENTINEL_HOST}:abc{SENTINEL_HOST}/db"],
)
def test_malformed_database_url_is_rejected_without_echo(url: str) -> None:
    with pytest.raises(ValidationError) as info:
        _strict(database_url=url)
    exc = info.value
    assert format_validation_errors(exc) == "DATABASE_URL is not a valid database URL"
    assert SENTINEL_HOST not in str(exc)
    assert exc.__cause__ is None
    assert exc.__context__ is None


# --- Several problems, modes ------------------------------------------------------------------


def test_strict_mode_with_nothing_set_reports_both_problems_in_one_error() -> None:
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None)  # APP_ENV defaults to production
    [error] = info.value.errors(include_input=False)
    assert "APP_SECRET_KEY" in error["msg"]
    assert "DATABASE_URL" in error["msg"]


def test_env_example_is_rejected_in_strict_mode() -> None:
    """Guards against .env.example drifting away from the placeholder lists."""
    if not ENV_EXAMPLE.exists():
        pytest.skip(".env.example not available (backend-only checkout)")
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=ENV_EXAMPLE, app_env="production")
    message = format_validation_errors(info.value)
    assert "APP_SECRET_KEY" in message
    assert "DATABASE_URL" in message


def test_development_allows_placeholders_and_warns_once() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        Settings(_env_file=None, app_env="development")
        Settings(_env_file=None, app_env="development")
    insecure = [w for w in caught if issubclass(w.category, InsecureSettingsWarning)]
    assert len(insecure) == 1
    assert PLACEHOLDER_SECRET not in str(insecure[0].message)


def test_development_with_secure_values_does_not_warn() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        Settings(
            _env_file=None,
            app_env="development",
            app_secret_key=GOOD_KEY,
            database_url=GOOD_URL,
        )


def test_test_env_allows_placeholders_silently() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        settings = Settings(_env_file=None, app_env="test")
    assert settings.app_secret_key.get_secret_value() == PLACEHOLDER_SECRET


def test_settings_load_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("APP_SECRET_KEY", GOOD_KEY)
    monkeypatch.setenv("DATABASE_URL", GOOD_URL)
    assert Settings(_env_file=None).app_env == "production"


# --- No leaks ---------------------------------------------------------------------------------


def _leak_free(text: str) -> None:
    for sentinel in (SENTINEL_KEY, SENTINEL_HOST, SENTINEL_PASSWORD):
        assert sentinel not in text


def test_errors_never_contain_secret_or_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    url = f"postgresql+psycopg://campnet:change-me@{SENTINEL_HOST}:5432/{SENTINEL_PASSWORD}"
    with pytest.raises(ValidationError) as info:
        _strict(app_secret_key=SENTINEL_KEY, database_url=url)
    exc = info.value
    _leak_free(str(exc))
    _leak_free(format_validation_errors(exc))
    _leak_free(repr(exc.errors(include_input=False, include_context=False, include_url=False)))

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("APP_SECRET_KEY", SENTINEL_KEY)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.chdir(tmp_path)  # no .env here; the guard reads the environment only
    with pytest.raises(SystemExit):
        load_settings_or_exit()
    err = capsys.readouterr().err
    _leak_free(err)


def test_real_database_password_never_appears_when_only_the_key_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    url = f"postgresql+psycopg://campnet:{SENTINEL_PASSWORD}@{SENTINEL_HOST}:5432/campnet"
    with pytest.raises(ValidationError) as info:
        _strict(app_secret_key=PLACEHOLDER_SECRET, database_url=url)
    message = format_validation_errors(info.value)
    assert "APP_SECRET_KEY" in message
    assert "DATABASE_URL" not in message
    _leak_free(str(info.value))
    _leak_free(message)

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        load_settings_or_exit()
    _leak_free(capsys.readouterr().err)


@pytest.mark.parametrize("app_env", ["development", "test"])
def test_unparseable_database_url_is_rejected_in_every_env(app_env: str) -> None:
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None, app_env=app_env, database_url="not a url")
    assert format_validation_errors(info.value) == "DATABASE_URL is not a valid database URL"


def test_non_secret_field_error_does_not_echo_input() -> None:
    with pytest.raises(ValidationError) as info:
        _strict(log_level=SENTINEL_PASSWORD)
    _leak_free(str(info.value))
    message = format_validation_errors(info.value)
    _leak_free(message)
    assert message.startswith("LOG_LEVEL: ")


# --- load_settings_or_exit --------------------------------------------------------------------


def _stderr_line_from_exit(capsys: pytest.CaptureFixture[str]) -> str:
    with pytest.raises(SystemExit) as info:
        load_settings_or_exit()
    assert info.value.code == 1
    assert info.value.__context__ is None
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert err.startswith("campnet: invalid configuration: ")
    return err


def test_load_settings_or_exit_prints_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.chdir(tmp_path)
    err = _stderr_line_from_exit(capsys)
    assert "configuration: APP_SECRET_KEY is" in err  # model-level error: no ": " field prefix


def test_load_settings_or_exit_handles_unparseable_complex_field(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("ALLOWED_ORIGINS", f"not-json-{SENTINEL_HOST}")
    monkeypatch.chdir(tmp_path)
    err = _stderr_line_from_exit(capsys)
    assert "allowed_origins" in err
    _leak_free(err)


def test_load_settings_or_exit_returns_cached_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.chdir(tmp_path)
    assert load_settings_or_exit() is get_settings()


# --- Entry points refuse to start (subprocess) ------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["-c", "import app.main"],
        ["-m", "app.worker"],
        ["-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "current"],
    ],
    ids=["api", "worker", "alembic"],
)
def test_entry_points_refuse_to_start_in_production(args: list[str], tmp_path: Path) -> None:
    env = {
        "APP_ENV": "production",
        "APP_SECRET_KEY": SENTINEL_KEY,
        "DATABASE_URL": f"postgresql+psycopg://campnet:change-me@{SENTINEL_HOST}:5432/db",
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(BACKEND_DIR),  # the backend isn't an installed package
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, test-only
        [sys.executable, *args],
        cwd=tmp_path,  # no .env here
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1
    assert "campnet: invalid configuration:" in result.stderr
    assert "Traceback" not in result.stderr
    _leak_free(result.stderr + result.stdout)
