"""Insert a row and report one named unique violation instead of raising it."""

from typing import Any

from psycopg import errors as pg_errors
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session


def add_if_unique(session: Session, row: Any, constraint: str) -> bool:
    """Add and flush ``row`` in a savepoint. False if ``constraint`` (a unique one) was violated.

    The flush must be inside the savepoint: outside it the error would surface at the caller's
    commit and the caller's transaction would be lost. Any other violation (another unique, a
    CHECK, a foreign key) is raised unchanged. ``from None`` keeps the SQL text out of the chain.
    """
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError as exc:
        orig = exc.orig
        if isinstance(orig, pg_errors.UniqueViolation) and orig.diag.constraint_name == constraint:
            return False
        raise
    return True
