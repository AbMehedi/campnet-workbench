"""Object storage (plan M2-06): an interface plus the local filesystem adapter."""

from app.core.config import Settings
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
    "new_key",
    "validate_key",
]


def build_storage(settings: Settings) -> ObjectStorage:
    if settings.storage_backend == "local":
        return LocalStorage(settings.local_media_root)
    raise StorageNotConfiguredError("s3-compatible storage is not implemented yet")
