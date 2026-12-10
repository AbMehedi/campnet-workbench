"""Object storage (plan M2-06): an interface plus the local filesystem adapter."""

from functools import lru_cache

from app.core.config import Settings, get_settings
from app.storage.base import (
    KEY_PATTERN,
    InvalidStorageKeyError,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    ObjectStorage,
    ObjectTooLargeError,
    ReadableBinary,
    StorageError,
    StorageKind,
    StorageNotConfiguredError,
    StoredObject,
    new_key,
    validate_key,
)
from app.storage.local import LocalStorage

__all__ = [
    "KEY_PATTERN",
    "InvalidStorageKeyError",
    "LocalStorage",
    "ObjectAlreadyExistsError",
    "ObjectNotFoundError",
    "ObjectStorage",
    "ObjectTooLargeError",
    "ReadableBinary",
    "StorageError",
    "StorageKind",
    "StorageNotConfiguredError",
    "StoredObject",
    "build_storage",
    "get_storage",
    "new_key",
    "validate_key",
]


def build_storage(settings: Settings) -> ObjectStorage:
    if settings.storage_backend == "local":
        return LocalStorage(settings.local_media_root)
    raise StorageNotConfiguredError("s3-compatible storage is not implemented yet")


@lru_cache
def get_storage() -> ObjectStorage:
    """The configured storage, built once per process (worker jobs; M2-05a2).

    Tests point it elsewhere with ``get_storage.cache_clear()`` and a patched setting, or by
    monkeypatching this function where it is used.
    """
    return build_storage(get_settings())
