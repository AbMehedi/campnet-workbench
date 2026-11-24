"""Source adapter registry (M2 plan §4 step 4a).

Adapters are looked up by ``(adapter_id, version)``. A batch records the version it was
imported with, so a later version never changes how an earlier batch is read.
"""

from collections.abc import Iterable, Mapping
from types import MappingProxyType

from app.ingestion.adapters.apify_facebook_posts import ApifyFacebookPostsV1
from app.ingestion.adapters.base import (
    MediaRef,
    NormalizedPost,
    NormalizedRecord,
    SourceAdapter,
    UnknownAdapterError,
)

__all__ = [
    "ADAPTERS",
    "MediaRef",
    "NormalizedPost",
    "NormalizedRecord",
    "SourceAdapter",
    "UnknownAdapterError",
    "build_registry",
    "get_adapter",
]


def build_registry(adapters: Iterable[SourceAdapter]) -> Mapping[tuple[str, int], SourceAdapter]:
    registry: dict[tuple[str, int], SourceAdapter] = {}
    for adapter in adapters:
        key = (adapter.adapter_id, adapter.version)
        if key in registry:
            raise ValueError("duplicate adapter registration")
        registry[key] = adapter
    return MappingProxyType(registry)


ADAPTERS = build_registry((ApifyFacebookPostsV1(),))


def get_adapter(adapter_id: str, version: int | None = None) -> SourceAdapter:
    """The adapter for ``adapter_id``: an exact version, or the highest one when ``None``."""
    if version is None:
        versions = [v for (key, v) in ADAPTERS if key == adapter_id]
        if not versions:
            raise UnknownAdapterError(f"unknown adapter {adapter_id!r}")
        version = max(versions)
    try:
        return ADAPTERS[(adapter_id, version)]
    except KeyError:
        raise UnknownAdapterError(f"unknown adapter {adapter_id!r} version {version}") from None
