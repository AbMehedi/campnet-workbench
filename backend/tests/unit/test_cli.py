"""Dev CLI without a database: usage, the strict-environment refusal, imports (plan M2-04e2)."""

import secrets
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn

import pytest

from app import cli
from app.core.config import get_settings

BACKEND_DIR = Path(__file__).parents[2]
GOOD_KEY = secrets.token_urlsafe(48)
GOOD_URL = "postgresql+psycopg://campnet:synthetic-test-password@localhost:5432/campnet"

PROJECT_ARGS = ["create-project", "--slug", "demo", "--name", "Demo", "--language", "bn"]


def _fail(*_args: object, **_kwargs: object) -> NoReturn:
    raise AssertionError("must not be called")


@pytest.fixture
def no_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "load_settings_or_exit", _fail)
    monkeypatch.setattr(cli, "get_sessionmaker", _fail)


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Real Settings in production (ADR 0004: a generated key and a real DB password)."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("APP_SECRET_KEY", GOOD_KEY)
    monkeypatch.setenv("DATABASE_URL", GOOD_URL)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["delete-project"],
        ["create-project", "--slug", "demo", "--name", "Demo"],
        ["create-data-source", "--project", "demo", "--name", "Demo"],
        ["create-proj", "--slug", "demo", "--name", "Demo", "--language", "bn"],
        ["create-project", "--sl", "demo", "--name", "Demo", "--language", "bn"],  # no abbrev
    ],
)
def test_usage_errors_return_2_before_settings_or_database(
    argv: list[str], no_side_effects: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(argv) == cli.EXIT_USAGE
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("argv", [["--help"], ["create-project", "--help"]])
def test_help_returns_0(
    argv: list[str], no_side_effects: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(argv) == cli.EXIT_OK
    assert "--name=-x" in capsys.readouterr().out


@pytest.mark.parametrize("env", ["production", "staging"])
def test_strict_environment_is_refused_before_the_database(
    env: str,
    production: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "get_sessionmaker", _fail)
    if env == "staging":  # not a valid APP_ENV today: is_strict must still be the gate
        monkeypatch.setattr(cli, "load_settings_or_exit", lambda: _StrictSettings())
    assert cli.main(PROJECT_ARGS) == cli.EXIT_REFUSED
    out, err = capsys.readouterr()
    assert out == ""
    assert err == cli.STRICT_REFUSAL + "\n"


class _StrictSettings:
    is_strict = True


def test_importing_the_cli_does_not_import_the_api_app() -> None:
    # A fresh interpreter, so modules other tests imported don't count. -I ignores PYTHONPATH and
    # the cwd, so the backend directory is put on sys.path explicitly.
    code = (
        f"import sys; sys.path.insert(0, {str(BACKEND_DIR)!r}); import app.cli; "
        "sys.exit('app.main' in sys.modules)"
    )
    argv = [sys.executable, "-I", "-c", code]
    result = subprocess.run(argv, check=False, capture_output=True)  # noqa: S603 - fixed argv
    assert result.returncode == 0, result.stderr
