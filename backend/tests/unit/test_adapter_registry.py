"""Adapter registry lookups and registration rules (M2 plan §4 step 4a)."""

import re

import pytest

from app.ingestion.adapters import (
    ADAPTERS,
    SourceAdapter,
    UnknownAdapterError,
    build_registry,
    get_adapter,
)
from app.ingestion.adapters.apify_facebook_posts import ApifyFacebookPostsV1
from app.models.source import ADAPTER_PATTERN, PLATFORM_PATTERN


def test_latest_and_exact_lookup() -> None:
    latest = get_adapter("apify.facebook_posts")
    assert latest.version == 1
    assert get_adapter("apify.facebook_posts", 1) is latest
    assert latest.source_platform == "facebook"


@pytest.mark.parametrize(
    ("adapter_id", "version"), [("apify.unknown", None), ("apify.facebook_posts", 2)]
)
def test_unknown_adapter(adapter_id: str, version: int | None) -> None:
    with pytest.raises(UnknownAdapterError) as excinfo:
        get_adapter(adapter_id, version)
    assert isinstance(excinfo.value, KeyError)


def test_duplicate_registration_is_refused() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        build_registry((ApifyFacebookPostsV1(), ApifyFacebookPostsV1()))


def test_registry_is_read_only() -> None:
    with pytest.raises(TypeError):
        ADAPTERS[("x", 1)] = ApifyFacebookPostsV1()  # type: ignore[index]


@pytest.mark.parametrize("key", list(ADAPTERS))
def test_registered_adapters_fit_the_data_source_columns(key: tuple[str, int]) -> None:
    adapter: SourceAdapter = ADAPTERS[key]  # mypy checks Protocol conformance
    # The same patterns as the data_sources CHECKs: an adapter the DB would refuse is unusable.
    assert re.fullmatch(ADAPTER_PATTERN.strip("^$"), adapter.adapter_id)
    assert re.fullmatch(PLATFORM_PATTERN.strip("^$"), adapter.source_platform)
    assert adapter.version > 0
    assert key == (adapter.adapter_id, adapter.version)
