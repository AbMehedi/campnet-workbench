"""``create_project`` and ``create_data_source`` (M2-04e; docs/plans/M2-04e-dev-services.md).

Synthetic data only. The services never commit, so these run on the rolled-back ``db_session``.
"""

from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError, ErrorCode
from app.ingestion.adapters import get_adapter
from app.models import DataSource, Project
from app.repositories import projects
from app.services.data_sources import create_data_source
from app.services.imports import verify_batch_adapter
from app.services.projects import create_project
from tests.integration.helpers import _batch, _hex32
from tests.support.apify_records import MIXED_TEXT

LANGUAGE_35 = "en" + "-abcdefgh" * 3 + "-abcde"
assert len(LANGUAGE_35) == 35


def _slug() -> str:
    return f"proj-{_hex32()[:8]}"


def _project(session: Session, **fields: Any) -> Project:
    values: dict[str, Any] = {"slug": _slug(), "name": "Synthetic", "default_language": "bn"}
    return create_project(session, **(values | fields))


def _count(session: Session, model: type[Project] | type[DataSource]) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def _refused(
    action: Any, field: str, *, code: ErrorCode = ErrorCode.VALIDATION_ERROR, status: int = 422
) -> AppError:
    with pytest.raises(AppError) as excinfo:
        action()
    err = excinfo.value
    assert (err.code, err.status_code) == (code, status)
    assert [d["field"] for d in err.details] == [field]
    return err


# --- create_project ----------------------------------------------------------------------------


def test_defaults(db_session: Session) -> None:
    project = _project(db_session)
    assert (project.timezone, project.status, project.description) == ("Asia/Dhaka", "active", "")
    assert project.id is not None and project.created_at is not None


def test_unicode_name_and_description_round_trip_byte_for_byte(db_session: Session) -> None:
    project = _project(db_session, name=MIXED_TEXT, description=MIXED_TEXT, timezone="Asia/Tokyo")
    db_session.expire(project)
    assert project.name.encode() == MIXED_TEXT.encode()
    assert project.description.encode() == MIXED_TEXT.encode()
    assert project.timezone == "Asia/Tokyo"


def test_the_longest_accepted_values(db_session: Session) -> None:
    project = _project(db_session, slug="a" * 63, name="n" * 200, default_language=LANGUAGE_35)
    assert (len(project.slug), len(project.name), len(project.default_language)) == (63, 200, 35)


@pytest.mark.parametrize("language", ["bn", "BN", "bn-BD", "en-Latn-US", "yue"])
def test_language_is_accepted_as_given(db_session: Session, language: str) -> None:
    assert _project(db_session, default_language=language).default_language == language


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "My-Project",
        "a_b",
        "-a",
        "a-",
        "a--b",
        "a b",
        "a" * 64,
        "a\n",
        "১২৩",
        "a\x00",
        "a\ud800",
    ],
)
def test_bad_slugs_are_refused(db_session: Session, slug: str) -> None:
    _refused(lambda: _project(db_session, slug=slug), "slug")
    assert _count(db_session, Project) == 0


@pytest.mark.parametrize("name", ["", "   ", " 　", "x" * 201, "a\x00b", "a\ud800", None, 7])
def test_bad_names_are_refused(db_session: Session, name: Any) -> None:
    _refused(lambda: _project(db_session, name=name), "name")
    assert _count(db_session, Project) == 0


@pytest.mark.parametrize(
    "language",
    [
        "",
        "b",
        "bn_BD",
        "123",
        "bn\n",
        "bn-",
        "bn-abcdefghi",
        LANGUAGE_35 + "x",
        "বাংলা",
        "বাং",
        "bn-১২",
        "bn\x00",
    ],
)
def test_bad_languages_are_refused(db_session: Session, language: str) -> None:
    _refused(lambda: _project(db_session, default_language=language), "default_language")
    assert _count(db_session, Project) == 0


@pytest.mark.parametrize("zone", ["", "Mars/Base", "../etc/passwd", "Asia/", "Asia/Dhaka\x00"])
def test_bad_timezones_are_refused(db_session: Session, zone: str) -> None:
    _refused(lambda: _project(db_session, timezone=zone), "timezone")
    assert _count(db_session, Project) == 0


@pytest.mark.parametrize("description", ["a\x00b", "a\ud800", 5])
def test_bad_descriptions_are_refused(db_session: Session, description: Any) -> None:
    _refused(lambda: _project(db_session, description=description), "description")
    assert _count(db_session, Project) == 0


@pytest.mark.parametrize(
    "field, value",
    [
        ("slug", "Zq7-Secret_Slug"),
        ("name", "Zq7-secret-name" * 20),
        ("default_language", "Zq7_secret"),
        ("timezone", "Zq7/secret"),
    ],
)
def test_errors_never_echo_the_value(db_session: Session, field: str, value: str) -> None:
    err = _refused(lambda: _project(db_session, **{field: value}), field)
    assert "Zq7" not in str(err) + repr(err.details) + err.message


def test_duplicate_slug_is_a_conflict_and_leaves_the_session_usable(db_session: Session) -> None:
    first = _project(db_session)
    _refused(
        lambda: _project(db_session, slug=first.slug),
        "project",
        code=ErrorCode.CONFLICT,
        status=409,
    )
    assert _count(db_session, Project) == 1
    assert _project(db_session).id != first.id  # the transaction is still usable


def test_a_slug_that_differs_only_by_case_is_invalid_not_a_duplicate(db_session: Session) -> None:
    first = _project(db_session, slug="alpha-one")
    _refused(lambda: _project(db_session, slug=first.slug.upper()), "slug")


def test_other_violations_are_raised_unchanged(db_session: Session) -> None:
    existing = _project(db_session)
    db_session.expunge(existing)  # so the next instance doesn't clash in the identity map
    check_violation = Project(slug=_slug(), name="", default_language="bn")  # ck_..._name_not_blank
    with pytest.raises(IntegrityError):
        projects.add(db_session, check_violation)
    same_key = Project(id=existing.id, slug=_slug(), name="x", default_language="bn")
    with pytest.raises(IntegrityError):  # a unique violation, but not of uq_projects_slug
        projects.add(db_session, same_key)
    assert _count(db_session, Project) == 1
    assert _project(db_session) is not None  # still usable


# --- create_data_source ------------------------------------------------------------------------


def _source(session: Session, project: Project, **fields: Any) -> DataSource:
    values: dict[str, Any] = {
        "project_slug": project.slug,
        "name": "Synthetic source",
        "adapter": "apify.facebook_posts",
    }
    return create_data_source(session, **(values | fields))


def test_data_source_platform_comes_from_the_adapter(db_session: Session) -> None:
    project = _project(db_session)
    source = _source(db_session, project, name=MIXED_TEXT, description=MIXED_TEXT)
    db_session.expire(source)
    assert (source.source_platform, source.adapter) == ("facebook", "apify.facebook_posts")
    assert source.project_id == project.id
    assert source.name.encode() == MIXED_TEXT.encode()
    assert source.description.encode() == MIXED_TEXT.encode()


def test_the_new_data_source_fits_an_import_batch(db_session: Session) -> None:
    source = _source(db_session, _project(db_session))
    batch = _batch(source)
    db_session.add(batch)
    db_session.flush()
    verify_batch_adapter(db_session, batch, get_adapter("apify.facebook_posts", 1))


@pytest.mark.parametrize("adapter", ["", "nope", "apify.unknown_thing", "Apify.Facebook_Posts"])
def test_unknown_adapters_are_refused(db_session: Session, adapter: str) -> None:
    project = _project(db_session)
    _refused(lambda: _source(db_session, project, adapter=adapter), "adapter")
    assert _count(db_session, DataSource) == 0


@pytest.mark.parametrize("slug", ["no-such-project", "Not A Slug", "a" * 62 + "-"])
def test_unknown_or_malformed_project_is_not_found(db_session: Session, slug: str) -> None:
    project = _project(db_session)
    _refused(
        lambda: _source(db_session, project, project_slug=slug),
        "project",
        code=ErrorCode.NOT_FOUND,
        status=404,
    )


@pytest.mark.parametrize("slug", ["", "a" * 64])
def test_blank_or_too_long_project_slug_is_invalid_input(db_session: Session, slug: str) -> None:
    project = _project(db_session)
    _refused(lambda: _source(db_session, project, project_slug=slug), "project")


@pytest.mark.parametrize("slug", ["a\x00", "a\ud800"])
def test_unstorable_project_slug_never_reaches_the_database(db_session: Session, slug: str) -> None:
    project = _project(db_session)
    _refused(lambda: _source(db_session, project, project_slug=slug), "project")


@pytest.mark.parametrize("name", ["", "  ", "x" * 201, "a\x00", "a\ud800"])
def test_bad_data_source_names_are_refused(db_session: Session, name: str) -> None:
    project = _project(db_session)
    _refused(lambda: _source(db_session, project, name=name), "name")
    assert _count(db_session, DataSource) == 0


def test_data_source_names_are_unique_per_project_only(db_session: Session) -> None:
    first, second = _project(db_session), _project(db_session)
    _source(db_session, first)
    _refused(
        lambda: _source(db_session, first),
        "data source",
        code=ErrorCode.CONFLICT,
        status=409,
    )
    assert _count(db_session, DataSource) == 1
    _source(db_session, second)  # the same name in another project is fine
    assert _count(db_session, DataSource) == 2


def test_errors_never_echo_a_data_source_value(db_session: Session) -> None:
    project = _project(db_session)
    err = _refused(lambda: _source(db_session, project, adapter="Zq7.secret"), "adapter")
    assert "Zq7" not in str(err) + repr(err.details) + err.message
