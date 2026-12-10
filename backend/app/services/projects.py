"""Create a project (dev services, M2-04e; rules in docs/plans/M2-04e-dev-services.md).

No update or delete exists, so slug immutability holds by absence. No actor yet: not safe to
expose before M4 adds a project-scoped permission check.
"""

import re
import zoneinfo
from functools import lru_cache

from sqlalchemy.orm import Session

from app.models import Project
from app.models.project import DEFAULT_TIMEZONE, SLUG_PATTERN
from app.repositories import projects
from app.services.errors import clean_text, conflict, invalid

_SLUG = re.compile(SLUG_PATTERN)
# Explicit ASCII classes: \\w, \\d and str.isalnum accept Bangla letters and digits.
_LANGUAGE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*")


def check_language_tag(value: object, field: str) -> str:
    """A BCP 47-shaped tag (``bn``, ``bn-BD``), ASCII only, at most 35 characters."""
    tag = clean_text(value, field, max_len=35)
    if _LANGUAGE.fullmatch(tag) is None:
        raise invalid(field, "must look like a BCP 47 tag, for example bn or bn-BD")
    return tag


@lru_cache
def _timezones() -> frozenset[str]:
    return frozenset(zoneinfo.available_timezones())


def is_valid_slug(value: str) -> bool:
    """``fullmatch``: with ``^...$``, ``match`` accepts a trailing newline, PostgreSQL does not."""
    return len(value) <= 63 and _SLUG.fullmatch(value) is not None


def create_project(
    session: Session,
    *,
    slug: str,
    name: str,
    default_language: str,
    timezone: str = DEFAULT_TIMEZONE,
    description: str = "",
) -> Project:
    """Insert a project; never commits. Raises ``AppError`` for bad input or a taken slug."""
    clean_text(slug, "slug", max_len=63)
    if not is_valid_slug(slug):
        raise invalid("slug", "use lowercase letters and digits, separated by single hyphens")
    clean_text(name, "name", max_len=200)
    check_language_tag(default_language, "default_language")
    clean_text(timezone, "timezone", max_len=64)
    if timezone not in _timezones():
        raise invalid("timezone", "is not a known IANA time zone")
    clean_text(description, "description", max_len=None, blank=True)

    project = Project(
        slug=slug,
        name=name,
        default_language=default_language,
        timezone=timezone,
        description=description,
    )
    if not projects.add(session, project):
        raise conflict("project")
    return project
