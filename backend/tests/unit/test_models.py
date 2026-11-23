"""Model-level checks that need no database (plan 0003)."""

from app.models import ProjectRole, ProjectStatus, UserStatus
from app.models.mixins import not_blank, one_of


def test_project_roles_are_the_agreed_set() -> None:
    # Changing this set needs a migration (CHECK ck_project_memberships_role) and plan/ADR update.
    assert [r.value for r in ProjectRole] == [
        "admin",
        "curator",
        "annotator",
        "reviewer",
        "adjudicator",
    ]


def test_status_values() -> None:
    assert [s.value for s in UserStatus] == ["active", "disabled"]
    assert [s.value for s in ProjectStatus] == ["active", "archived"]


def test_check_expression_helpers() -> None:
    assert one_of("status", UserStatus) == "status IN ('active', 'disabled')"
    assert not_blank("name") == "name ~ '[^[:space:]]'"
