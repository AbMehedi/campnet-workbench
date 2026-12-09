"""Job error codes and enum ↔ migration literals (plan M2-05a1). No database."""

from pathlib import Path

import pytest

from app.ingestion.issues import FileErrorCode
from app.models import JobStatus, JobType
from app.models.job import ERROR_CODE_PATTERN
from app.services.jobs import JobErrorCode, check_error_code

MIGRATION = (
    Path(__file__).parents[2] / "migrations" / "versions" / "a5e1c0f3b7d2_processing_jobs.py"
)


@pytest.mark.parametrize("code", [*JobErrorCode, *FileErrorCode, "A", "X" * 64])
def test_valid_error_codes(code: str) -> None:
    assert check_error_code(code) == code


@pytest.mark.parametrize(
    "code",
    [
        "",
        "worker_lost",
        "Worker_Lost",
        "WORKER LOST",
        "1WORKER",
        "_WORKER",
        "X" * 65,
        "WORKER_LOST\n",
        "কোড",  # Bangla
        "WORKER-LOST",
        "connection refused at /var/lib/x",  # exception text
    ],
)
def test_invalid_error_codes(code: str) -> None:
    with pytest.raises(ValueError):
        check_error_code(code)


def test_model_pattern_matches_service_pattern() -> None:
    assert ERROR_CODE_PATTERN == "^[A-Z][A-Z0-9_]{0,63}$"


def test_migration_literals_match_enums() -> None:
    text = MIGRATION.read_text()
    statuses = ", ".join(f"'{s.value}'" for s in JobStatus)
    types = ", ".join(f"'{t.value}'" for t in JobType)
    assert f"status IN ({statuses})" in text
    assert f"job_type IN ({types})" in text
    assert ERROR_CODE_PATTERN in text
