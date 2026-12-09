"""Dev CLI (M2-04e2; rules in docs/plans/M2-04e2-dev-cli.md). Synthetic data only.

    python -m app.cli create-project --slug demo --name Demo --language bn
    python -m app.cli create-data-source --project demo --name "Demo posts" \\
        --adapter apify.facebook_posts

Runs only with APP_ENV=development or test: projects made here have no members until M4.
stdout is exactly the new ID. Exit codes: 0 done, 1 refused, 2 usage, 3 unexpected error.
The CLI only parses and prints; the rules live in app.services. It never imports app.main
(that would build the app and install the stdout log handler) and sets up no logging.
"""

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import Final

from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.core.config import load_settings_or_exit
from app.core.errors import AppError, ErrorCode
from app.db.session import get_sessionmaker
from app.models.project import DEFAULT_TIMEZONE
from app.services.data_sources import create_data_source
from app.services.projects import create_project

EXIT_OK: Final = 0
EXIT_REFUSED: Final = 1
EXIT_USAGE: Final = 2
EXIT_UNEXPECTED: Final = 3

STRICT_REFUSAL: Final = "campnet: the dev CLI runs only with APP_ENV=development or test"

# Service field names → the option the user typed. Other fields are spelled like their option.
_FLAGS: Final = {"default_language": "--language", "project": "--project"}

# Fixed hints by exception type; the exception text is never printed (it can hold SQL or the URL).
_HINTS: Final[dict[type[Exception], str]] = {
    OperationalError: "database unavailable",
    ProgrammingError: "run alembic upgrade head",
}

_EPILOG = "A value that starts with '-' must be written with '=', for example --name=-x."


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="CampNet dev CLI (development and test only, synthetic data only).",
        epilog=_EPILOG,
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    project = commands.add_parser(
        "create-project", help="create a project; prints its ID", epilog=_EPILOG, allow_abbrev=False
    )
    project.add_argument("--slug", required=True)
    project.add_argument("--name", required=True)
    project.add_argument("--language", required=True, help="BCP 47 tag, for example bn")
    project.add_argument("--timezone", default=DEFAULT_TIMEZONE)
    project.add_argument("--description", default="")

    source = commands.add_parser(
        "create-data-source",
        help="create a data source; prints its ID",
        epilog=_EPILOG,
        allow_abbrev=False,
    )
    source.add_argument("--project", required=True, help="the project's slug")
    source.add_argument("--name", required=True)
    source.add_argument("--adapter", required=True, help="for example apify.facebook_posts")
    source.add_argument("--description", default="")
    return parser


def _create(args: argparse.Namespace) -> Callable[[Session], str]:
    if args.command == "create-project":
        return lambda session: str(
            create_project(
                session,
                slug=args.slug,
                name=args.name,
                default_language=args.language,
                timezone=args.timezone,
                description=args.description,
            ).id
        )
    return lambda session: str(
        create_data_source(
            session,
            project_slug=args.project,
            name=args.name,
            adapter=args.adapter,
            description=args.description,
        ).id
    )


def _refusal(exc: AppError) -> str:
    """One line. A validation error names the option; NOT_FOUND/CONFLICT name the thing."""
    parts = [f"campnet: {exc.code}: {exc.message}"]
    for detail in exc.details:
        field = str(detail.get("field"))
        if exc.code == ErrorCode.VALIDATION_ERROR:
            field = _FLAGS.get(field, "--" + field.replace("_", "-"))
        parts.append(f"{field}: {detail.get('reason')}")
    return " ".join(parts)


def _unexpected(exc: Exception) -> str:
    line = f"campnet: unexpected error ({type(exc).__name__})"
    hint = next((text for kind, text in _HINTS.items() if isinstance(exc, kind)), None)
    return f"{line}: {hint}" if hint else line


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse: usage error (2) or --help (0)
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE

    settings = load_settings_or_exit()  # bad configuration: one line, exit 1 (ADR 0004)
    if settings.is_strict:
        print(STRICT_REFUSAL, file=sys.stderr)
        return EXIT_REFUSED

    create = _create(args)
    try:
        with get_sessionmaker()() as session:
            new_id = create(session)
            session.commit()
    except AppError as exc:
        print(_refusal(exc), file=sys.stderr)
        return EXIT_REFUSED
    except Exception as exc:  # noqa: BLE001 - type name and a fixed hint only, never the text
        print(_unexpected(exc), file=sys.stderr)
        return EXIT_UNEXPECTED

    # Only after the session has closed: a failed commit or close never leaves an ID on stdout.
    print(new_id)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
