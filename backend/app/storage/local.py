"""Local filesystem object storage (plan M2-06).

Layout: ``<root>/<kind>/<first 2 hex>/<32 hex>``. Writes go to a temporary file in the target
directory and are linked into place with ``os.link``, which never replaces an existing file, so
two writers can't overwrite each other.

OS errors are turned into `StorageError` raised *outside* the ``except`` block, so neither the
message nor the exception chain carries a path (AGENTS.md rule 6).
"""

import hashlib
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import IO

from app.storage.base import (
    InvalidStorageKeyError,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    ObjectTooLargeError,
    ReadableBinary,
    StorageError,
    StoredObject,
    validate_key,
)

CHUNK_BYTES = 64 * 1024
DIR_MODE = 0o750
FILE_MODE = 0o600
_FAILED = "storage operation failed"


def _os[**P, T](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Call ``fn``; an `OSError` becomes a path-free `StorageError` with no chained cause."""
    try:
        return fn(*args, **kwargs)
    except OSError:
        pass
    raise StorageError(_FAILED)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = _os(os.write, fd, view)
        view = view[written:]


def _close_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


class LocalStorage:
    backend_name = "local"

    def __init__(self, root: Path) -> None:
        # Resolved once: the root may be a symlink (volumes often are).
        self._root = root.resolve()

    def _path(self, key: str) -> Path:
        validate_key(key)  # before any path is built
        kind, name = key.split("/")
        path = self._root / kind / name[:2] / name
        # Defence in depth against bad keys (the pattern already excludes them), not against
        # someone with write access to the root.
        if not _os(path.resolve).is_relative_to(self._root):
            raise InvalidStorageKeyError()
        return path

    def _make_dirs(self, leaf: Path) -> None:
        # One level at a time: mkdir(parents=True) would give intermediate directories the
        # default mode instead of DIR_MODE.
        # The root's own ancestors are outside storage and keep their default modes.
        _os(self._root.mkdir, mode=DIR_MODE, parents=True, exist_ok=True)
        _os(leaf.parent.mkdir, mode=DIR_MODE, exist_ok=True)
        _os(leaf.mkdir, mode=DIR_MODE, exist_ok=True)

    def put(self, key: str, source: ReadableBinary, *, max_bytes: int) -> StoredObject:
        path = self._path(key)
        if max_bytes < 1:
            raise ValueError("max_bytes must be at least 1")
        if path.exists():  # fast path; os.link below is the real guard
            raise ObjectAlreadyExistsError()

        self._make_dirs(path.parent)
        tmp = path.parent / f".tmp-{uuid.uuid4().hex}"  # never matches KEY_PATTERN
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
        fd = _os(os.open, tmp, flags, FILE_MODE)
        try:
            digest = hashlib.sha256()
            size = 0
            while True:
                # Never consume more than max_bytes + 1 bytes from a runaway stream.
                chunk = source.read(min(CHUNK_BYTES, max_bytes + 1 - size))
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ObjectTooLargeError()
                digest.update(chunk)
                _write_all(fd, chunk)
            _os(os.fsync, fd)
            self._link(tmp, path)
            self._fsync_dir(path.parent)
        finally:
            _close_quietly(fd)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return StoredObject(key=key, byte_size=size, sha256=digest.hexdigest())

    @staticmethod
    def _link(tmp: Path, path: Path) -> None:
        try:
            os.link(tmp, path)
            return
        except FileExistsError:
            taken = True
        except OSError:
            taken = False
        raise ObjectAlreadyExistsError() if taken else StorageError(_FAILED)

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        fd = _os(os.open, directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            _os(os.fsync, fd)
        finally:
            _close_quietly(fd)

    def open(self, key: str) -> IO[bytes]:
        path = self._path(key)
        try:
            return path.open("rb")
        except FileNotFoundError:
            missing = True
        except OSError:
            missing = False
        raise ObjectNotFoundError() if missing else StorageError(_FAILED)

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()
