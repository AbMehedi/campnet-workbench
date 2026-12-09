"""The dev CLI without a database (M2-04e2). A fake session factory stands in for the real one."""

import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from psycopg import errors as pg_errors
from sqlalchemy.exc import OperationalError, ProgrammingError

from app import cli
from app.core.config import Settings, get_settings
from app.core.errors import AppError, ErrorCode
from app.services.errors import conflict, invalid

BACKEND = Path(__file__).parents[2]
PROJECT = ["create-project", "--slug", "demo", "--name", "Synthetic demo", "--language", "bn"]
NEW_ID = uuid.UUID("01234567-89ab-7cde-8f01-23456789abcd")


class _Factory:
    """Stands in for ``sessionmaker``: ``begin()`` is a context manager yielding a sentinel."""

    def __init__(self, on_exit: Exception | None = None) -> None:
        self.on_exit = on_exit
        self.opened = 0

    def begin(self) -> _Factory:
        self.opened += 1
        return self

    def __enter__(self) -> object:
        return object()

    def __exit__(self, exc_type: object, *rest: object) -> None:
        if exc_type is None and self.on_exit is not None:
            raise self.on_exit  # a failed commit


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> _Factory:
    fake = _Factory()
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: fake)
    monkeypatch.setattr(cli, "load_settings_or_exit", lambda: _settings("test"))
    monkeypatch.setattr(cli, "create_project", lambda *a, **k: SimpleNamespace(id=NEW_ID))
    monkeypatch.setattr(cli, "create_data_source", lambda *a, **k: SimpleNamespace(id=NEW_ID))
    return fake


def _settings(env: Literal["development", "test", "production"]) -> Settings:
    # model_construct: real production settings need a 32-character key and a real database
    # password (ADR 0004), which this test is not about.
    return Settings.model_construct(app_env=env)


def _run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str, str]:
    code = cli.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


# --- usage ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["no-such-command"],
        ["create-project"],
        ["create-project", "--slug", "a", "--name", "n"],  # no language
        ["create-project", "--slu", "a", "--name", "n", "--language", "bn"],  # abbreviation
        ["create-data-source", "--project", "p", "--name", "n"],  # no adapter
    ],
)
def test_usage_errors_return_2(
    factory: _Factory, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    code, out, err = _run(capsys, argv)
    assert (code, out) == (2, "")
    assert "usage:" in err
    assert factory.opened == 0


def test_help_returns_0(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = _run(capsys, ["--help"])
    assert code == 0 and "create-project" in out and "--name=-x" in out


def test_a_value_starting_with_a_dash_parses_with_an_equals_sign() -> None:
    args = cli.build_parser().parse_args(
        ["create-project", "--slug", "a", "--name=-x", "--language", "bn"]
    )
    assert args.name == "-x" and args.timezone == "Asia/Dhaka" and args.description == ""


# --- the guard and the output rules ----------------------------------------------------------


def test_production_is_refused_before_any_session(
    factory: _Factory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_settings_or_exit", lambda: _settings("production"))

    def untouchable() -> None:
        raise AssertionError("the guard must run before any session machinery")

    monkeypatch.setattr(cli, "get_sessionmaker", untouchable)
    code, out, err = _run(capsys, PROJECT)
    assert (code, out) == (1, "")
    assert err == "campnet: this command is only for development and test environments\n"


@pytest.mark.parametrize("env", ["development", "test"])
def test_development_and_test_pass_the_guard(
    factory: _Factory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env: Literal["development", "test"],
) -> None:
    monkeypatch.setattr(cli, "load_settings_or_exit", lambda: _settings(env))
    assert _run(capsys, PROJECT) == (0, f"{NEW_ID}\n", "")


def test_both_commands_print_exactly_the_id(
    factory: _Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    source = ["create-data-source", "--project", "demo", "--name", "n", "--adapter", "a.b"]
    assert _run(capsys, PROJECT) == (0, f"{NEW_ID}\n", "")
    assert _run(capsys, source) == (0, f"{NEW_ID}\n", "")
    assert factory.opened == 2


def test_a_refusal_prints_fixed_text_only(
    factory: _Factory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise invalid("slug", "use lowercase letters")

    monkeypatch.setattr(cli, "create_project", refuse)
    assert _run(capsys, PROJECT) == (1, "", "campnet: slug: use lowercase letters\n")

    def duplicate(*args: Any, **kwargs: Any) -> None:
        raise conflict("project")

    monkeypatch.setattr(cli, "create_project", duplicate)
    assert _run(capsys, PROJECT) == (1, "", "campnet: project: already exists\n")


# --- unexpected errors ------------------------------------------------------------------------


def test_a_failed_commit_prints_no_id(
    factory: _Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    factory.on_exit = OperationalError("SELECT secret-value", {}, Exception("secret-value"))
    code, out, err = _run(capsys, PROJECT)
    assert (code, out) == (3, "")
    assert err == "campnet: unexpected error (OperationalError): database unavailable\n"


def test_unexpected_errors_show_only_the_type(
    factory: _Factory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("secret-value")

    monkeypatch.setattr(cli, "create_project", boom)
    code, out, err = _run(capsys, PROJECT)
    assert (code, out) == (3, "")
    assert err == "campnet: unexpected error (RuntimeError)\n"


def test_an_unmigrated_database_gets_a_fixed_hint(
    factory: _Factory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing_table(*args: Any, **kwargs: Any) -> None:
        raise ProgrammingError("SELECT secret-value", {}, pg_errors.UndefinedTable("secret-value"))

    monkeypatch.setattr(cli, "create_project", missing_table)
    code, out, err = _run(capsys, PROJECT)
    assert (code, out) == (3, "")
    assert err == (
        "campnet: unexpected error (ProgrammingError): "
        "database not migrated: run alembic upgrade head\n"
    )


def test_other_programming_errors_get_no_hint(
    factory: _Factory, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def syntax(*args: Any, **kwargs: Any) -> None:
        raise ProgrammingError("SELECT secret-value", {}, pg_errors.SyntaxError("secret-value"))

    monkeypatch.setattr(cli, "create_project", syntax)
    assert _run(capsys, PROJECT)[2] == "campnet: unexpected error (ProgrammingError)\n"


# --- import hygiene ---------------------------------------------------------------------------


def test_importing_the_cli_does_not_import_the_app() -> None:
    # A fresh interpreter, so other tests' imports can't hide a leak. app.main builds the app
    # and installs the stdout JSON log handler when imported.
    result = subprocess.run(
        [sys.executable, "-c", "import sys, app.cli; print('app.main' in sys.modules)"],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "False"


# --- configuration and error formatting ----------------------------------------------------------


def test_bad_configuration_exits_1_with_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("APP_ENV", "staging")  # not one of the three environments
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: pytest.fail("no session"))
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit) as excinfo:
            cli.main(PROJECT)
    finally:
        get_settings.cache_clear()
    out, err = capsys.readouterr()
    assert (excinfo.value.code, out) == (1, "")
    assert err.startswith("campnet: invalid configuration") and err.count("\n") == 1
    assert "staging" not in err  # names the field, never the value


def test_a_refusal_without_details_falls_back_to_the_message() -> None:
    assert cli._refusal(AppError(ErrorCode.CONFLICT, "fixed message")) == "fixed message"
    odd = AppError(ErrorCode.CONFLICT, "fixed message", details=[{"location": None}])
    assert cli._refusal(odd) == "fixed message"
