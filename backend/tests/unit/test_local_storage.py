"""Local object storage (plan M2-06). Synthetic bytes only."""

import hashlib
import io
import os
import stat
import tempfile
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from app.core.config import Settings
from app.storage import (
    KEY_PATTERN,
    InvalidStorageKeyError,
    LocalStorage,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    ObjectStorage,
    ObjectTooLargeError,
    StorageError,
    StorageNotConfiguredError,
    build_storage,
    new_key,
)
from app.storage import local as local_module

HEX = "0123456789abcdef" * 2
KEY = f"media/{HEX}"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "store"


@pytest.fixture
def storage(root: Path) -> LocalStorage:
    return LocalStorage(root)


@pytest.fixture(autouse=True)
def _umask() -> Iterator[None]:
    old = os.umask(0o022)
    yield
    os.umask(old)


def object_path(root: Path, key: str) -> Path:
    kind, name = key.split("/")
    return root / kind / name[:2] / name


def leftovers(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


class ShortReads:
    """Returns at most 7 bytes per read, as sockets and pipes may."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, size: int = -1, /) -> bytes:
        return self._buf.read(7 if size < 0 else min(size, 7))


class CountingReader:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)
        self.consumed = 0

    def read(self, size: int = -1, /) -> bytes:
        chunk = self._buf.read(size)
        self.consumed += len(chunk)
        return chunk


class SourceFailedError(Exception):
    pass


class FailingReader:
    def __init__(self) -> None:
        self._calls = 0

    def read(self, size: int = -1, /) -> bytes:
        self._calls += 1
        if self._calls > 1:
            raise SourceFailedError("source failed")
        return b"x" * 10


def test_conforms_to_protocol(storage: LocalStorage) -> None:
    s: ObjectStorage = storage  # checked by mypy
    assert s.backend_name == "local"


def test_new_key_matches_pattern_and_is_unique() -> None:
    a, b = new_key("imports"), new_key("media")
    assert KEY_PATTERN.fullmatch(a) and a.startswith("imports/")
    assert KEY_PATTERN.fullmatch(b) and b.startswith("media/")
    assert new_key("media") != new_key("media")


@pytest.mark.parametrize(
    "data",
    [b"", b"synthetic bytes", bytes(range(256)) * 700],  # empty, small, several chunks
    ids=["empty", "small", "multi-chunk"],
)
def test_round_trip(storage: LocalStorage, data: bytes) -> None:
    stored = storage.put(KEY, io.BytesIO(data), max_bytes=1 << 20)
    assert stored.key == KEY
    assert stored.byte_size == len(data)
    assert stored.sha256 == hashlib.sha256(data).hexdigest()
    assert len(stored.sha256) == 64 and stored.sha256 == stored.sha256.lower()
    assert storage.exists(KEY)
    with storage.open(KEY) as f:
        assert f.read() == data


def test_short_reads_and_spooled_file(storage: LocalStorage) -> None:
    data = b"0123456789" * 50
    stored = storage.put(KEY, ShortReads(data), max_bytes=1000)
    assert stored.sha256 == hashlib.sha256(data).hexdigest()

    key2 = new_key("imports")
    with tempfile.SpooledTemporaryFile(max_size=16) as spooled:
        spooled.write(data)
        spooled.seek(0)
        assert storage.put(key2, spooled, max_bytes=1000).byte_size == len(data)


def test_put_reads_from_current_position(storage: LocalStorage) -> None:
    src = io.BytesIO(b"headerBODY")
    src.seek(6)
    storage.put(KEY, src, max_bytes=100)
    with storage.open(KEY) as f:
        assert f.read() == b"BODY"


BAD_KEYS = [
    "../x",
    "imports/../../etc",
    f"media/{HEX.upper()}",
    f"exports/{HEX}",
    f"/media/{HEX}",
    f"media/{HEX[:-1]}\x00",
    f"media/{HEX}\n",
    f"media/{HEX[:31]}",
    f"media/{HEX}0",
    "",
    f"media/{HEX[:31]}ক",  # Bangla letter
    f"media/{HEX[:31]}১",  # Bangla digit
    f"media/{HEX[:31]}０",  # full-width digit
    f"media\\{HEX}",
]


@pytest.mark.parametrize("key", BAD_KEYS)
def test_invalid_keys_rejected(storage: LocalStorage, root: Path, key: str) -> None:
    with pytest.raises(InvalidStorageKeyError):
        storage.put(key, io.BytesIO(b"x"), max_bytes=10)
    with pytest.raises(InvalidStorageKeyError):
        storage.open(key)
    with pytest.raises(InvalidStorageKeyError):
        storage.exists(key)
    assert not root.exists()


def test_existing_key_is_not_overwritten(storage: LocalStorage) -> None:
    storage.put(KEY, io.BytesIO(b"first"), max_bytes=10)
    with pytest.raises(ObjectAlreadyExistsError):
        storage.put(KEY, io.BytesIO(b"second"), max_bytes=10)
    with storage.open(KEY) as f:
        assert f.read() == b"first"


def test_race_lost_at_link_keeps_first_object(storage: LocalStorage, root: Path) -> None:
    """The final file appears after the fast-path check: os.link is the real guard."""
    target = object_path(root, KEY)

    class RacingReader:
        def __init__(self) -> None:
            self._done = False

        def read(self, size: int = -1, /) -> bytes:
            if self._done:
                return b""
            self._done = True
            target.write_bytes(b"winner")  # the other writer
            return b"loser"

    with pytest.raises(ObjectAlreadyExistsError) as exc_info:
        storage.put(KEY, RacingReader(), max_bytes=10)
    assert_no_leak(exc_info.value, root, KEY)
    assert target.read_bytes() == b"winner"
    assert leftovers(root) == [target]


def test_size_cap_is_exact(storage: LocalStorage, root: Path) -> None:
    assert storage.put(KEY, io.BytesIO(b"x" * 100), max_bytes=100).byte_size == 100

    src = CountingReader(b"y" * 10_000)
    key2 = new_key("media")
    with pytest.raises(ObjectTooLargeError):
        storage.put(key2, src, max_bytes=100)
    assert src.consumed == 101
    assert not storage.exists(key2)
    assert leftovers(root) == [object_path(root, KEY)]


def test_size_cap_across_chunks(storage: LocalStorage, root: Path) -> None:
    cap = local_module.CHUNK_BYTES + 5
    src = CountingReader(b"z" * (3 * local_module.CHUNK_BYTES))
    with pytest.raises(ObjectTooLargeError):
        storage.put(KEY, src, max_bytes=cap)
    assert src.consumed == cap + 1
    assert leftovers(root) == []


def test_max_bytes_must_be_positive(storage: LocalStorage) -> None:
    with pytest.raises(ValueError):
        storage.put(KEY, io.BytesIO(b""), max_bytes=0)


def test_source_error_propagates_and_leaves_nothing(storage: LocalStorage, root: Path) -> None:
    with pytest.raises(SourceFailedError):
        storage.put(KEY, FailingReader(), max_bytes=100)
    assert not storage.exists(KEY)
    assert leftovers(root) == []


def test_missing_object_and_missing_root(storage: LocalStorage, root: Path) -> None:
    assert not root.exists()
    assert storage.exists(KEY) is False
    with pytest.raises(ObjectNotFoundError):
        storage.open(KEY)
    storage.put(new_key("media"), io.BytesIO(b"x"), max_bytes=1)
    assert storage.exists(KEY) is False
    with pytest.raises(ObjectNotFoundError):
        storage.open(KEY)


def test_open_on_directory_is_storage_error(storage: LocalStorage, root: Path) -> None:
    object_path(root, KEY).mkdir(parents=True)
    with pytest.raises(StorageError) as exc_info:
        storage.open(KEY)
    assert type(exc_info.value) is StorageError
    assert storage.exists(KEY) is False


def test_file_and_directory_modes(storage: LocalStorage, root: Path) -> None:
    storage.put(KEY, io.BytesIO(b"x"), max_bytes=1)
    path = object_path(root, KEY)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for directory in (root, root / "media", path.parent):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o750


def test_symlinked_root(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    storage = LocalStorage(link)
    storage.put(KEY, io.BytesIO(b"x"), max_bytes=1)
    assert object_path(real, KEY).read_bytes() == b"x"
    assert storage.exists(KEY)


def test_symlink_escaping_root_is_refused(
    storage: LocalStorage, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "media").mkdir(parents=True)
    (root / "media" / HEX[:2]).symlink_to(outside)
    with pytest.raises(InvalidStorageKeyError):
        storage.put(KEY, io.BytesIO(b"x"), max_bytes=1)
    assert list(outside.iterdir()) == []


def assert_no_leak(exc: BaseException, root: Path, key: str) -> None:
    text = str(exc)
    assert str(root) not in text and key not in text and key.split("/")[1] not in text
    assert "/" not in text
    assert exc.__cause__ is None
    assert exc.__context__ is None


@pytest.mark.parametrize("target", ["open", "fsync", "link", "write"])
def test_os_errors_do_not_leak(
    storage: LocalStorage, root: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    real: Callable[..., object] = getattr(os, target)
    secret = str(object_path(root, KEY))

    def failing(*args: object, **kwargs: object) -> object:
        # Only fail calls on our own objects (os.open is also used for the directory fsync).
        if target == "open" and not str(args[0]).startswith(str(root.resolve())):
            return real(*args, **kwargs)
        raise OSError(13, f"synthetic failure at {secret}", secret)

    monkeypatch.setattr(os, target, failing)
    with pytest.raises(StorageError) as exc_info:
        storage.put(KEY, io.BytesIO(b"synthetic"), max_bytes=100)
    monkeypatch.undo()

    assert type(exc_info.value) is StorageError
    assert_no_leak(exc_info.value, root, KEY)
    assert not storage.exists(KEY)
    assert [p for p in leftovers(root) if p.name.startswith(".tmp-")] == []


def test_directory_fsync_failure_after_link(
    storage: LocalStorage, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan decision 2: a failed put does not prove nothing was stored."""
    real_open = os.open

    def failing_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if flags & os.O_DIRECTORY:
            raise OSError(13, f"synthetic failure at {path}", str(path))
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", failing_open)
    with pytest.raises(StorageError) as exc_info:
        storage.put(KEY, io.BytesIO(b"synthetic"), max_bytes=100)
    monkeypatch.undo()

    assert type(exc_info.value) is StorageError
    assert_no_leak(exc_info.value, root, KEY)
    assert storage.exists(KEY)  # linked before the directory fsync failed
    assert [p for p in leftovers(root) if p.name.startswith(".tmp-")] == []


def test_error_messages_never_leak(storage: LocalStorage, root: Path) -> None:
    storage.put(KEY, io.BytesIO(b"x"), max_bytes=1)
    errors: list[BaseException] = []
    for action in (
        lambda: storage.put(KEY, io.BytesIO(b"x"), max_bytes=1),
        lambda: storage.put(new_key("media"), io.BytesIO(b"xx"), max_bytes=1),
        lambda: storage.open(new_key("imports")),
        lambda: storage.open("../" + KEY),
    ):
        with pytest.raises(StorageError) as exc_info:
            action()
        errors.append(exc_info.value)
    for exc in errors:
        assert_no_leak(exc, root, KEY)


def make_settings(**overrides: object) -> Settings:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return Settings(_env_file=None, app_env="test", **overrides)  # type: ignore[arg-type]


def test_build_storage_local(tmp_path: Path) -> None:
    storage = build_storage(make_settings(local_media_root=tmp_path))
    assert isinstance(storage, LocalStorage)
    key = new_key("imports")
    storage.put(key, io.BytesIO(b"x"), max_bytes=1)
    assert object_path(tmp_path, key).is_file()


def test_build_storage_s3_not_configured() -> None:
    with pytest.raises(StorageNotConfiguredError):
        build_storage(make_settings(storage_backend="s3-compatible"))
