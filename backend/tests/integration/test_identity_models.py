"""Database constraints for users, projects and memberships (plan 0003). Synthetic data only."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from psycopg import errors as pg_errors
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    Project,
    ProjectMembership,
    ProjectRole,
    ProjectStatus,
    User,
    UserStatus,
)

UNIQUE = "23505"
CHECK = "23514"
RESTRICT = "23001"  # ON DELETE RESTRICT reports restrict_violation
NOT_NULL = "23502"

# Bangla with combining marks (ক্ষ, ি), ZWJ/ZWNJ, emoji and Latin — synthetic text.
MIXED_TEXT = "ক্ষিপ্র‍তা ‌পরীক্ষা 🇧🇩👩🏽‍💻 test প্রকল্প"
assert "‍" in MIXED_TEXT and "‌" in MIXED_TEXT  # guard against editors stripping them


def _user(**overrides: Any) -> User:
    fields: dict[str, Any] = {
        "email": f"user-{uuid.uuid4().hex[:8]}@example.org",
        "display_name": "Test User",
    }
    return User(**(fields | overrides))


def _project(**overrides: Any) -> Project:
    fields: dict[str, Any] = {
        "slug": f"proj-{uuid.uuid4().hex[:8]}",
        "name": "Test Project",
        "default_language": "bn",
    }
    return Project(**(fields | overrides))


def _expect_violation(
    session: Session, sqlstate: str, constraint: str | None, action: Callable[[], object]
) -> None:
    """Run ``action`` in a savepoint; assert it fails with this SQLSTATE and constraint."""
    with pytest.raises(IntegrityError) as excinfo:
        with session.begin_nested():
            action()
            session.flush()
    orig = excinfo.value.orig
    assert isinstance(orig, pg_errors.Error)
    assert orig.sqlstate == sqlstate
    if constraint is not None:
        assert orig.diag.constraint_name == constraint


def _add(session: Session, obj: object) -> Callable[[], object]:
    return lambda: session.add(obj)


def test_defaults_and_ids(db_session: Session) -> None:
    user, project = _user(), _project()
    db_session.add_all([user, project])
    db_session.flush()
    db_session.refresh(user)
    db_session.refresh(project)

    assert user.status == UserStatus.ACTIVE
    assert project.status == ProjectStatus.ACTIVE
    assert project.timezone == "Asia/Dhaka"
    assert project.description == ""
    assert user.id.version == 7 and project.id.version == 7
    # timestamptz is stored as an absolute instant; the display offset depends on the
    # server's TimeZone setting, so only require tz-awareness here.
    for ts in (user.created_at, user.updated_at, project.created_at):
        assert ts.tzinfo is not None


def test_raw_sql_insert_gets_server_defaults(db_session: Session) -> None:
    project = db_session.execute(
        text(
            "INSERT INTO projects (slug, name, default_language) "
            "VALUES ('raw-insert', 'Raw', 'bn') RETURNING id, timezone, status, description"
        )
    ).one()
    assert project.id.version == 7
    assert (project.timezone, project.status, project.description) == ("Asia/Dhaka", "active", "")

    user = db_session.execute(
        text(
            "INSERT INTO users (email, display_name) "
            "VALUES ('raw@example.org', 'Raw') RETURNING id, status"
        )
    ).one()
    assert user.id.version == 7
    assert user.status == "active"


def test_default_language_is_required(db_session: Session) -> None:
    with pytest.raises(IntegrityError) as excinfo, db_session.begin_nested():
        db_session.add(_project(default_language=None))
        db_session.flush()
    orig = excinfo.value.orig
    assert isinstance(orig, pg_errors.Error)
    assert orig.sqlstate == NOT_NULL
    assert orig.diag.column_name == "default_language"


@pytest.mark.parametrize("blank", ["", " ", "\t"])
def test_blank_default_language_rejected(db_session: Session, blank: str) -> None:
    _expect_violation(
        db_session,
        CHECK,
        "ck_projects_default_language_not_blank",
        _add(db_session, _project(default_language=blank)),
    )


def test_updated_at_advances_on_orm_update(db_session: Session) -> None:
    project = _project()
    db_session.add(project)
    db_session.flush()
    # now() is the transaction start time: backdate so the update is observable.
    db_session.execute(
        text("UPDATE projects SET updated_at = now() - interval '1 hour' WHERE id = :id"),
        {"id": project.id},
    )
    db_session.refresh(project)
    before = project.updated_at
    project.name = "Renamed"
    db_session.flush()
    db_session.refresh(project)
    assert project.updated_at > before


@pytest.mark.parametrize("status", list(UserStatus))
def test_every_user_status_is_accepted(db_session: Session, status: UserStatus) -> None:
    db_session.add(_user(status=status))
    db_session.flush()


@pytest.mark.parametrize("status", list(ProjectStatus))
def test_every_project_status_is_accepted(db_session: Session, status: ProjectStatus) -> None:
    db_session.add(_project(status=status))
    db_session.flush()


@pytest.mark.parametrize("role", list(ProjectRole))
def test_every_role_is_accepted(db_session: Session, role: ProjectRole) -> None:
    # Guards enum/CHECK drift, which Alembic autogenerate does not compare.
    user, project = _user(), _project()
    db_session.add_all([user, project])
    db_session.flush()
    db_session.add(ProjectMembership(project_id=project.id, user_id=user.id, role=role))
    db_session.flush()


def test_unknown_status_and_role_rejected(db_session: Session) -> None:
    user, project = _user(), _project()
    db_session.add_all([user, project])
    db_session.flush()
    _expect_violation(db_session, CHECK, "ck_users_status", _add(db_session, _user(status="x")))
    _expect_violation(
        db_session, CHECK, "ck_projects_status", _add(db_session, _project(status="deleted"))
    )
    _expect_violation(
        db_session,
        CHECK,
        "ck_project_memberships_role",
        _add(db_session, ProjectMembership(project_id=project.id, user_id=user.id, role="owner")),
    )


def test_email_unique_case_insensitive(db_session: Session) -> None:
    db_session.add(_user(email="Alice@Example.org"))
    db_session.flush()
    _expect_violation(
        db_session,
        UNIQUE,
        "uq_users_email_lower",
        _add(db_session, _user(email="alice@example.ORG")),
    )


@pytest.mark.parametrize(
    ("email", "constraint"),
    [
        (" a@example.org", "ck_users_email_no_whitespace"),
        ("a b@example.org", "ck_users_email_no_whitespace"),
        ("a@example.org\n", "ck_users_email_no_whitespace"),
        ("not-an-email", "ck_users_email_has_at"),
        ("@example.org", "ck_users_email_has_at"),
    ],
)
def test_malformed_email_rejected(db_session: Session, email: str, constraint: str) -> None:
    _expect_violation(db_session, CHECK, constraint, _add(db_session, _user(email=email)))


@pytest.mark.parametrize("slug", ["a", "camp-net-2026", "x1-y2-z3", "a" * 63])
def test_valid_slugs(db_session: Session, slug: str) -> None:
    db_session.add(_project(slug=slug))
    db_session.flush()


@pytest.mark.parametrize(
    "slug", ["", "Camp", "camp net", "-camp", "camp-", "camp--net", "camp_net", "প্রকল্প"]
)
def test_invalid_slugs(db_session: Session, slug: str) -> None:
    _expect_violation(
        db_session, CHECK, "ck_projects_slug_format", _add(db_session, _project(slug=slug))
    )


def test_slug_too_long_rejected(db_session: Session) -> None:
    # varchar(63) overflow is SQLSTATE 22001 (string_data_right_truncation) → DataError.
    with pytest.raises(DataError) as excinfo, db_session.begin_nested():
        db_session.add(_project(slug="a" * 64))
        db_session.flush()
    orig = excinfo.value.orig
    assert isinstance(orig, pg_errors.Error) and orig.sqlstate == "22001"


def test_duplicate_slug_rejected(db_session: Session) -> None:
    db_session.add(_project(slug="same-slug"))
    db_session.flush()
    _expect_violation(
        db_session, UNIQUE, "uq_projects_slug", _add(db_session, _project(slug="same-slug"))
    )


@pytest.mark.parametrize("blank", ["", "   ", "\t", "\n \t"])
def test_blank_names_rejected(db_session: Session, blank: str) -> None:
    _expect_violation(
        db_session,
        CHECK,
        "ck_users_display_name_not_blank",
        _add(db_session, _user(display_name=blank)),
    )
    _expect_violation(
        db_session, CHECK, "ck_projects_name_not_blank", _add(db_session, _project(name=blank))
    )


def test_multiple_roles_duplicates_and_revoke(db_session: Session) -> None:
    user, project = _user(), _project()
    db_session.add_all([user, project])
    db_session.flush()

    def grant(role: ProjectRole) -> ProjectMembership:
        return ProjectMembership(project_id=project.id, user_id=user.id, role=role)

    annotator = grant(ProjectRole.ANNOTATOR)
    db_session.add_all([annotator, grant(ProjectRole.REVIEWER)])
    db_session.flush()

    _expect_violation(
        db_session,
        UNIQUE,
        "uq_project_memberships_active_role",
        _add(db_session, grant(ProjectRole.ANNOTATOR)),
    )

    # Revoke keeps the row as history; the role can then be granted again.
    db_session.refresh(annotator)
    annotator.revoked_at = datetime.now(UTC) + timedelta(seconds=1)
    db_session.flush()
    db_session.add(grant(ProjectRole.ANNOTATOR))
    db_session.flush()

    rows = db_session.scalars(
        select(ProjectMembership.revoked_at).where(
            ProjectMembership.user_id == user.id, ProjectMembership.role == ProjectRole.ANNOTATOR
        )
    ).all()
    assert len(rows) == 2 and sum(r is None for r in rows) == 1


def test_revoked_before_created_rejected(db_session: Session) -> None:
    user, project = _user(), _project()
    db_session.add_all([user, project])
    db_session.flush()
    membership = ProjectMembership(
        project_id=project.id,
        user_id=user.id,
        role=ProjectRole.CURATOR,
        revoked_at=datetime(2000, 1, 1, tzinfo=UTC),
    )
    _expect_violation(
        db_session,
        CHECK,
        "ck_project_memberships_revoked_after_created",
        _add(db_session, membership),
    )


def test_delete_with_memberships_is_restricted(db_session: Session) -> None:
    user, project = _user(), _project()
    db_session.add_all([user, project])
    db_session.flush()
    db_session.add(ProjectMembership(project_id=project.id, user_id=user.id, role="annotator"))
    db_session.flush()

    # ORM deletes: passive_deletes="all" means the ORM never nulls the FK first.
    _expect_violation(
        db_session,
        RESTRICT,
        "fk_project_memberships_project_id_projects",
        lambda: db_session.delete(project),
    )
    _expect_violation(
        db_session,
        RESTRICT,
        "fk_project_memberships_user_id_users",
        lambda: db_session.execute(delete(User).where(User.id == user.id)),
    )


def test_unicode_round_trip_is_byte_identical(db_session: Session) -> None:
    user = _user(display_name=MIXED_TEXT)
    project = _project(name=MIXED_TEXT, description=MIXED_TEXT + "\n" + MIXED_TEXT)
    db_session.add_all([user, project])
    db_session.flush()
    db_session.expire_all()

    row = db_session.execute(
        select(User.display_name, Project.name, Project.description)
        .where(User.id == user.id)
        .join(Project, Project.id == project.id)
    ).one()
    assert row.display_name.encode() == MIXED_TEXT.encode()
    assert row.name.encode() == MIXED_TEXT.encode()
    assert row.description == MIXED_TEXT + "\n" + MIXED_TEXT
