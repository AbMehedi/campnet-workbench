"""The dev CLI against the test database, with real commits (M2-04e2).

Synthetic data only. ``committed_sessionmaker`` empties every table after each test.
"""

import os
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, pool, select
from sqlalchemy.orm import sessionmaker

from app import cli
from app.core.config import Settings
from app.models import DataSource, Project
from tests.integration.helpers import Factory
from tests.support.apify_records import MIXED_TEXT

BACKEND = Path(__file__).parents[2]
Run = tuple[int, str, str]


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> Run:
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def _project_args(slug: str = "demo", **extra: str) -> list[str]:
    fields = {"--name": "Synthetic demo", "--language": "bn"} | extra
    return ["create-project", "--slug", slug, *(a for kv in fields.items() for a in kv)]


def _source_args(project: str = "demo", **extra: str) -> list[str]:
    fields = {"--name": "Synthetic source", "--adapter": "apify.facebook_posts"} | extra
    return ["create-data-source", "--project", project, *(a for kv in fields.items() for a in kv)]


def _count(sm: Factory, model: type[Project] | type[DataSource]) -> int:
    with sm() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def test_create_project_prints_exactly_the_id(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _project_args("demo-one", **{"--name": MIXED_TEXT, "--timezone": "Asia/Tokyo"})
    code, out, err = _run(capsys, *args, "--description", MIXED_TEXT)
    assert (code, err) == (0, "")
    assert out.endswith("\n") and out.count("\n") == 1
    project_id = uuid.UUID(out.strip())
    with committed_sessionmaker() as session:
        project = session.get(Project, project_id)
        assert project is not None and project.slug == "demo-one"
        assert project.name.encode() == MIXED_TEXT.encode()
        assert project.description.encode() == MIXED_TEXT.encode()
        assert (project.default_language, project.timezone) == ("bn", "Asia/Tokyo")


def test_create_data_source_sees_the_committed_project(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    _, project_out, _ = _run(capsys, *_project_args())
    named = _source_args(**{"--name": MIXED_TEXT})
    code, out, err = _run(capsys, *named, "--description", MIXED_TEXT)
    assert (code, err) == (0, "")
    with committed_sessionmaker() as session:
        source = session.get(DataSource, uuid.UUID(out.strip()))
        assert source is not None
        assert source.project_id == uuid.UUID(project_out.strip())
        assert (source.source_platform, source.adapter) == ("facebook", "apify.facebook_posts")
        assert source.name.encode() == MIXED_TEXT.encode()
        assert source.description.encode() == MIXED_TEXT.encode()


@pytest.mark.parametrize(
    "argv",
    [
        _project_args("Zq7-Secret_Slug"),
        _project_args(**{"--language": "Zq7_secret"}),
        _project_args(**{"--timezone": "Zq7/secret"}),
        _project_args(**{"--name": "Zq7\x00name"}),
        _project_args(**{"--name": "   "}),
        _source_args("zq7-no-such-project"),
        _source_args(**{"--adapter": "Zq7.secret"}),
        _source_args(**{"--name": ""}),
    ],
    ids=["slug", "language", "timezone", "nul", "blank", "no-project", "adapter", "no-name"],
)
def test_refusals_print_one_fixed_line_and_no_value(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    assert _run(capsys, *_project_args())[0] == 0  # a project for the data-source cases
    code, out, err = _run(capsys, *argv)
    assert (code, out) == (1, "")
    assert err.startswith("campnet: ") and err.count("\n") == 1
    assert "Zq7" not in err
    assert _count(committed_sessionmaker, DataSource) == 0


def test_duplicates_are_refused_and_leave_nothing_behind(
    committed_sessionmaker: Factory, capsys: pytest.CaptureFixture[str]
) -> None:
    sm = committed_sessionmaker
    assert _run(capsys, *_project_args())[0] == 0
    assert _run(capsys, *_project_args(**{"--name": "Zq7 other"})) == (
        1,
        "",
        "campnet: project: already exists\n",
    )
    assert _count(sm, Project) == 1
    assert _run(capsys, *_source_args())[0] == 0
    assert _run(capsys, *_source_args()) == (1, "", "campnet: data source: already exists\n")
    assert _count(sm, DataSource) == 1


def _subprocess(settings: Settings, *argv: str) -> subprocess.CompletedProcess[str]:
    inherited = {k: v for k, v in os.environ.items() if k not in {"PYTHONWARNINGS", "FORCE_COLOR"}}
    env = inherited | {
        "APP_ENV": "development",  # with the placeholder secret of .env.example: it only warns
        "APP_SECRET_KEY": "change-me",
        "DATABASE_URL": settings.database_url,
        "REDIS_URL": settings.redis_url,
    }
    return subprocess.run(  # noqa: S603 - fixed arguments, test only
        [sys.executable, "-m", "app.cli", *argv],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_the_real_entry_point(committed_sessionmaker: Factory, test_settings: Settings) -> None:
    done = _subprocess(test_settings, *_project_args("demo-subprocess"))
    assert done.returncode == 0
    # stdout is exactly the ID. stderr may carry the settings warning, so it isn't asserted.
    assert done.stdout == f"{uuid.UUID(done.stdout.strip())}\n"
    assert "Traceback" not in done.stderr
    refused = _subprocess(test_settings, *_project_args("Bad_Slug"))
    assert refused.returncode == 1 and refused.stdout == ""
    assert refused.stderr.splitlines()[-1].startswith("campnet: slug: ")
    assert _count(committed_sessionmaker, Project) == 1


def test_an_unmigrated_database_gets_the_migration_hint(
    make_database: Callable[[], str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The unit tests hand-build the exception: check that a real missing table has this shape."""
    empty = create_engine(make_database(), poolclass=pool.NullPool)
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: sessionmaker(bind=empty))
    try:
        code, out, err = _run(capsys, *_project_args())
    finally:
        empty.dispose()
    assert (code, out) == (3, "")
    assert err == (
        "campnet: unexpected error (ProgrammingError): "
        "database not migrated: run alembic upgrade head\n"
    )
