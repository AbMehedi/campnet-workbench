"""Dev CLI: create a project and a data source (M2-04e2; docs/plans/M2-04e2-dev-cli.md).

    python -m app.cli create-project --slug S --name N --language bn
    python -m app.cli create-data-source --project S --name N --adapter apify.facebook_posts

stdout is exactly the new ID, or empty. Exit codes: 0 success, 1 refused, 2 usage, 3 unexpected.
Our own output carries IDs, field names, fixed reasons and exception type names only: no
traceback, SQL or exception text (AGENTS.md rule 6). Two things are not ours: argparse usage
errors echo what was typed, and in development the settings warning (``warnings.warn``) adds a
``file:line`` prefix. It never imports ``app.main`` (that installs the stdout JSON log handler)
and configures no logging.
"""

import argparse
import sys
import uuid
from collections.abc import Sequence
from typing import Any

from psycopg import errors as pg_errors
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.core.config import load_settings_or_exit
from app.core.errors import AppError
from app.db.session import get_sessionmaker
from app.models.project import DEFAULT_TIMEZONE
from app.services.data_sources import create_data_source
from app.services.projects import create_project


def _create_project(session: Session, args: argparse.Namespace) -> uuid.UUID:
    return create_project(
        session,
        slug=args.slug,
        name=args.name,
        default_language=args.language,
        timezone=args.timezone,
        description=args.description,
    ).id


def _create_data_source(session: Session, args: argparse.Namespace) -> uuid.UUID:
    return create_data_source(
        session,
        project_slug=args.project,
        name=args.name,
        adapter=args.adapter,
        description=args.description,
    ).id


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Create projects and data sources (development and test only).",
        epilog="A value that starts with '-' must be written --name=-x.",
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    project = commands.add_parser(
        "create-project", help="create a project, print its ID", allow_abbrev=False
    )
    project.add_argument("--slug", required=True)
    project.add_argument("--name", required=True)
    project.add_argument("--language", required=True, help="BCP 47 tag, for example bn")
    project.add_argument("--timezone", default=DEFAULT_TIMEZONE)
    project.add_argument("--description", default="")
    project.set_defaults(run=_create_project)

    source = commands.add_parser(
        "create-data-source", help="create a data source, print its ID", allow_abbrev=False
    )
    source.add_argument("--project", required=True, help="the project's slug")
    source.add_argument("--name", required=True)
    source.add_argument("--adapter", required=True, help="for example apify.facebook_posts")
    source.add_argument("--description", default="")
    source.set_defaults(run=_create_data_source)
    return parser


def _refusal(exc: AppError) -> str:
    parts = [f"{d['field']}: {d['reason']}" for d in exc.details if "field" in d and "reason" in d]
    return "; ".join(parts) or exc.message


def _unexpected(exc: Exception) -> str:
    """The exception's type and a fixed hint chosen from the type alone, never its text."""
    line = f"unexpected error ({type(exc).__name__})"
    if isinstance(exc, OperationalError):
        return f"{line}: database unavailable"
    if isinstance(exc, ProgrammingError) and isinstance(exc.orig, pg_errors.UndefinedTable):
        return f"{line}: database not migrated: run alembic upgrade head"
    return line


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # usage errors and --help: return the code, so callers can test it
        return exc.code if isinstance(exc.code, int) else 2

    settings = load_settings_or_exit()
    if settings.is_strict:  # production, and any environment ADR 0004 treats as strict
        print(
            "campnet: this command is only for development and test environments", file=sys.stderr
        )
        return 1

    new_id: Any
    try:
        with get_sessionmaker().begin() as session:
            new_id = args.run(session, args)
        # The transaction has committed: only now is it safe to print the ID.
    except AppError as exc:
        print(f"campnet: {_refusal(exc)}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"campnet: {_unexpected(exc)}", file=sys.stderr)
        return 3
    print(new_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
