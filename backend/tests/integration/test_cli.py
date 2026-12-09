"""Dev CLI against a real database (plan docs/plans/M2-04e2-dev-cli.md). Synthetic data only.

The CLI commits through the cached ``get_sessionmaker()``, which ``test_settings`` points at the
throwaway database; ``committed_sessionmaker`` empties the tables afterwards. Failure tests patch
``app.cli.get_sessionmaker`` with ``monkeypatch``, so it is restored after each test.
"""

import uuid
import warnings
from collections.abc import Callable

import pytest
from sqlalchemy import create_engine, func, pool, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app import cli
from app.core.config import InsecureSettingsWarning, Settings
from app.models import DataSource, Project
from tests.support.apify_records import MIXED_TEXT

Factory = sessionmaker[Session]
SENTINEL_VALUE = "Zq7-secret-value-9x8y"
SECRET_PASSWORD = "Zq7pw-unreachable-4k2j"  # noqa: S105 - synthetic sentinel
UNREACHABLE_HOST_PORT = "127.0.0.1:1"


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def _new_project(capsys: pytest.CaptureFixture[str], slug: str = "demo", *extra: str) -> str:
    code, out, err = _run(
        capsys, "create-project", "--slug", slug, "--name", "Demo", "--language", "bn", *extra
    )
    assert (code, err) == (0, "")
    return out


def _count(sm: Factory, model: type[Project] | type[DataSource]) -> int:
    with sm() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def _assert_uuid_line(out: str) -> uuid.UUID:
    assert out.endswith("\n") and out.count("\n") == 1
    return uuid.UUID(out.removesuffix("\n"))


# --- Success ------------------------------------------------------------------------------------


def test_create_project_prints_only_the_id_and_commits(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    project_id = _assert_uuid_line(_new_project(capsys))
    with committed_sessionmaker() as session:  # a new session: it really committed
        project = session.get_one(Project, project_id)
    assert (project.slug, project.default_language, project.timezone) == (
        "demo",
        "bn",
        "Asia/Dhaka",
    )
    assert project.description == ""


def test_create_project_passes_every_option_and_round_trips_unicode(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(
        capsys,
        "create-project",
        "--slug=unicode-demo",
        f"--name={MIXED_TEXT}",
        "--language=bn-BD",
        "--timezone=UTC",
        f"--description={MIXED_TEXT}",
    )
    assert code == 0
    with committed_sessionmaker() as session:
        project = session.get_one(Project, _assert_uuid_line(out))
    assert (project.name, project.description) == (MIXED_TEXT, MIXED_TEXT)
    assert (project.default_language, project.timezone) == ("bn-BD", "UTC")


def test_create_data_source_takes_the_platform_from_the_adapter(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    project_id = _assert_uuid_line(_new_project(capsys))
    code, out, err = _run(
        capsys,
        "create-data-source",
        "--project",
        "demo",
        "--name",
        MIXED_TEXT,
        "--adapter",
        "apify.facebook_posts",
        "--description",
        MIXED_TEXT,
    )
    assert (code, err) == (0, "")
    with committed_sessionmaker() as session:
        source = session.get_one(DataSource, _assert_uuid_line(out))
    assert (source.project_id, source.source_platform) == (project_id, "facebook")
    assert (source.name, source.description) == (MIXED_TEXT, MIXED_TEXT)


def test_a_value_starting_with_a_dash_works_with_equals(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(capsys, "create-project", "--slug", "dash", "--name=-x", "--language", "bn")
    assert code == 0
    with committed_sessionmaker() as session:
        assert session.get_one(Project, _assert_uuid_line(out)).name == "-x"


def test_development_with_placeholder_secrets_keeps_stdout_to_the_id(
    committed_sessionmaker: Factory,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.delenv("APP_SECRET_KEY", raising=False)
    monkeypatch.setattr(cli, "load_settings_or_exit", lambda: Settings(_env_file=None))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _, out, _ = _run(
            capsys, "create-project", "--slug", "dev", "--name", "D", "--language", "bn"
        )
    assert any(issubclass(w.category, InsecureSettingsWarning) for w in caught)
    _assert_uuid_line(out)  # stderr is not part of the contract here


# --- Refusals (exit 1) --------------------------------------------------------------------------


def test_duplicate_slug_is_a_conflict(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    _new_project(capsys)
    code, out, err = _run(
        capsys, "create-project", "--slug", "demo", "--name", "Other", "--language", "bn"
    )
    assert (code, out) == (1, "")
    assert err == (
        "campnet: CONFLICT: The request conflicts with existing data. project: already exists\n"
    )
    assert _count(committed_sessionmaker, Project) == 1


def test_duplicate_data_source_name_is_a_conflict(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    _new_project(capsys)
    argv = ("create-data-source", "--project", "demo", "--name", "S", "--adapter")
    assert _run(capsys, *argv, "apify.facebook_posts")[0] == 0
    code, out, err = _run(capsys, *argv, "apify.facebook_posts")
    assert (code, out) == (1, "")
    assert err.startswith("campnet: CONFLICT: ") and "data source: already exists" in err
    assert _count(committed_sessionmaker, DataSource) == 1


@pytest.mark.parametrize(
    ("option", "flag"),
    [("--slug", "--slug"), ("--language", "--language"), ("--timezone", "--timezone")],
)
def test_invalid_project_input_names_the_option_and_never_echoes_the_value(
    option: str,
    flag: str,
    committed_sessionmaker: Factory,
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = {"--slug": "demo", "--name": "Demo", "--language": "bn", "--timezone": "UTC"}
    args[option] = SENTINEL_VALUE
    code, out, err = _run(capsys, "create-project", *[x for kv in args.items() for x in kv])
    assert (code, out) == (1, "")
    assert err.startswith(
        f"campnet: VALIDATION_ERROR: The request contains invalid fields. {flag}:"
    )
    assert err.count("\n") == 1
    assert SENTINEL_VALUE not in err
    assert _count(committed_sessionmaker, Project) == 0


def test_a_lone_surrogate_from_argv_is_refused_without_crashing(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    # Python decodes invalid UTF-8 in argv to lone surrogates (surrogateescape).
    code, out, err = _run(
        capsys, "create-project", "--slug", "demo", "--name", "bad\udcff", "--language", "bn"
    )
    assert (code, out) == (1, "")
    assert "VALIDATION_ERROR" in err and "--name:" in err


def test_invalid_project_slug_on_a_data_source_names_the_project_option(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(
        capsys,
        "create-data-source",
        "--project",
        "bad\x00",
        "--name",
        "S",
        "--adapter",
        "apify.facebook_posts",
    )
    assert (code, out) == (1, "")
    assert err.startswith("campnet: VALIDATION_ERROR: ") and " --project: " in err


def test_unknown_adapter_and_unknown_project_are_refused(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    _new_project(capsys)
    code, out, err = _run(
        capsys,
        "create-data-source",
        "--project",
        "demo",
        "--name",
        "S",
        "--adapter",
        SENTINEL_VALUE,
    )
    assert (code, out) == (1, "")
    assert "VALIDATION_ERROR" in err and "--adapter: is not a registered adapter" in err
    assert SENTINEL_VALUE not in err

    code, out, err = _run(
        capsys,
        "create-data-source",
        "--project",
        "missing",
        "--name",
        "S",
        "--adapter",
        "apify.facebook_posts",
    )
    assert (code, out) == (1, "")
    assert err == "campnet: NOT_FOUND: Resource not found. project: not found\n"
    assert _count(committed_sessionmaker, DataSource) == 0


# --- Unexpected errors (exit 3) -----------------------------------------------------------------


def _use_engine_at(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    engine = create_engine(url, poolclass=pool.NullPool, connect_args={"connect_timeout": 2})
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: factory)


def test_unreachable_database_prints_a_fixed_hint_and_no_connection_details(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = make_url(test_settings.database_url).set(
        host="127.0.0.1", port=1, password=SECRET_PASSWORD
    )
    _use_engine_at(monkeypatch, url.render_as_string(hide_password=False))
    code, out, err = _run(
        capsys, "create-project", "--slug", "demo", "--name", "Demo", "--language", "bn"
    )
    assert (code, out) == (3, "")
    assert err == "campnet: unexpected error (OperationalError): database unavailable\n"
    assert SECRET_PASSWORD not in err and UNREACHABLE_HOST_PORT not in err


def test_failed_commit_leaves_stdout_empty(
    committed_sessionmaker: Factory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _broken_commit(_self: Session) -> None:
        raise OperationalError("COMMIT", {}, Exception("synthetic"))

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", _broken_commit)
        code, out, err = _run(
            capsys, "create-project", "--slug", "demo", "--name", "Demo", "--language", "bn"
        )
    assert (code, out) == (3, "")
    assert err == "campnet: unexpected error (OperationalError): database unavailable\n"
    assert _count(committed_sessionmaker, Project) == 0


def test_unmigrated_database_hints_at_alembic(
    make_database: Callable[[], str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _use_engine_at(monkeypatch, make_database())  # empty: no tables
    code, out, err = _run(
        capsys, "create-project", "--slug", "demo", "--name", "Demo", "--language", "bn"
    )
    assert (code, out) == (3, "")
    assert err == "campnet: unexpected error (ProgrammingError): run alembic upgrade head\n"
