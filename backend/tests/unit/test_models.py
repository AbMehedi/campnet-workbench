"""Model-level checks that need no database (plan 0003)."""

from app.models import (
    DuplicatePolicy,
    ImportFormat,
    ProjectRole,
    ProjectStatus,
    RecordOutcome,
    UserStatus,
)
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


def test_import_enum_values() -> None:
    # Changing these needs a migration (CHECKs on import_batches / raw_records) and plan update.
    assert [f.value for f in ImportFormat] == ["json", "jsonl"]
    assert [p.value for p in DuplicatePolicy] == ["skip_existing"]
    assert [o.value for o in RecordOutcome] == ["accepted", "duplicate", "rejected"]


def test_check_expression_helpers() -> None:
    assert one_of("status", UserStatus) == "status IN ('active', 'disabled')"
    assert not_blank("name") == "name ~ '[^[:space:]]'"
