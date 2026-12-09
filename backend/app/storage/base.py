"""Object storage interface (plan M2-06, design §2, §4.3, §11.3).

Objects are byte streams under internal keys (`imports/<32 hex>`, `media/<32 hex>`). They are
written once and never overwritten or deleted. Storage does not look at content: callers that
must reject bad content validate it before `put` (plan M2-06, decision 1).

Error messages are fixed strings. They never contain the storage root, a path, a key or an OS
error text (AGENTS.md rule 6), so callers may surface them.
"""

import re
import uuid
from dataclasses import dataclass
from typing import IO, Literal, Protocol

StorageKind = Literal["imports", "media"]

KEY_PATTERN = re.compile(r"(imports|media)/[0-9a-f]{32}")


class StorageError(Exception):
    """A storage operation failed. The message is safe to surface."""


class InvalidStorageKeyError(StorageError):
    def __init__(self) -> None:
        super().__init__("invalid storage key")


class ObjectAlreadyExistsError(StorageError):
    def __init__(self) -> None:
        super().__init__("storage object already exists")


class ObjectNotFoundError(StorageError):
    def __init__(self) -> None:
        super().__init__("storage object not found")


class ObjectTooLargeError(StorageError):
    def __init__(self) -> None:
        super().__init__("storage object exceeds the size limit")


class StorageNotConfiguredError(StorageError):
    """The configured storage backend can't be used (mapped to SERVICE_UNAVAILABLE)."""


@dataclass(frozen=True, slots=True)
class StoredObject:
    key: str
    byte_size: int
    sha256: str  # 64 lowercase hex characters


class ReadableBinary(Protocol):
    """What `put` reads from: any binary stream (files, spooled temp files, request bodies)."""

    def read(self, size: int = -1, /) -> bytes: ...


class ObjectStorage(Protocol):
    @property
    def backend_name(self) -> str: ...

    def put(self, key: str, source: ReadableBinary, *, max_bytes: int) -> StoredObject:
        """Store ``source`` (read from its current position to EOF) under ``key``.

        Raises `ObjectTooLargeError` past ``max_bytes`` and `ObjectAlreadyExistsError` if the key is
        taken; nothing is stored then. Errors raised by ``source`` propagate unchanged. A
        `StorageError` does not prove nothing was stored: never reuse a key after a failed put.
        """
        ...

    def open(self, key: str) -> IO[bytes]:
        """Return the object opened for reading; use it as a context manager.

        The handle may expose a backend location (``name``, ``repr``): never log it or pass it
        anywhere that reports it (AGENTS.md rule 6).
        """
        ...

    def exists(self, key: str) -> bool: ...


def new_key(kind: StorageKind) -> str:
    return f"{kind}/{uuid.uuid4().hex}"


def validate_key(key: str) -> str:
    if not KEY_PATTERN.fullmatch(key):
        raise InvalidStorageKeyError()
    return key
