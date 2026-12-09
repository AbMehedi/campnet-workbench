# M2-06 — Storage interface + local filesystem adapter
Roadmap: M2-06 · Status: done (approved by the maintainer, 2026-12-10) · Date: 2026-12-10

Branch `feat/M2-06-storage`, from `main` (`727a846`). Detailed spec: `M2-implementation.md`
Step 7 (this plan refines it and supersedes it where they differ). Design §2 (storage interface,
parity), §4.3 and §11.3 (internal keys, no path traversal, private storage). ADR 0008 §9
(downloads stored exactly as received).

## Goal
Backend code can store a stream of bytes under an internal key and read it back, with its size
and SHA-256, through an interface that a later S3-compatible adapter can implement. The import
job (M2-05a), media attach (M2-07b) and media download (M2-08) build on it.

## Scope
- In: `backend/app/storage/{__init__,base,local}.py`, unit tests in
  `backend/tests/unit/test_local_storage.py`.
- Out (later slices): S3-compatible adapter; deletion and retention; serving media (M4-06);
  database columns that hold storage keys (M2-05a, M2-07a); content validation (M2-05b uploads,
  M2-07b and M2-08 images); a storage check in `/health/ready` (with M2-05b); an `exports` kind
  (M5-03). No settings, Compose or migration changes: `storage_backend` and `local_media_root`
  exist, and `backend` and `worker` already share the `media` volume at
  `/var/lib/campnet/media` (`worker-health` must not get it).

## Decisions (maintainer, 2026-12-10)
1. **Callers validate before `put`.** Storage stores bytes and nothing else. A caller that must
   reject bad content (wrong type, undecodable image) spools to a temporary file, validates, then
   calls `put`. Invalid content never reaches storage, so storage needs no delete or staging.
   `put` still enforces a byte cap itself, because it is the last line against a runaway stream.
2. **Orphans are accepted.** If `put` succeeds and the caller's database transaction then fails,
   the object stays with no row pointing to it. Objects are never deleted, so this costs disk
   only; a later admin check can list them. Callers `put` before they commit, never after, so a
   committed row never points to a missing object. Likewise, **a failed `put` does not prove
   nothing was stored** (e.g. the directory `fsync` fails after the link): callers treat the key
   as used and never retry with the same key.
3. **No readiness check yet**: added with M2-05b, when the API first writes to storage.
4. **The caller supplies the key** (`new_key(kind)`), as in Step 7, so it can log or record it;
   `ObjectAlreadyExistsError` is then only reachable through a caller bug or a race, and is a guard.

## Design
`base.py`
- `StorageKind = Literal["imports", "media"]`.
- `KEY_PATTERN = re.compile(r"(imports|media)/[0-9a-f]{32}")`, always used with `fullmatch`
  (no `$`, which would accept a trailing newline).
- `new_key(kind: StorageKind) -> str` returns `f"{kind}/{uuid.uuid4().hex}"`.
- `validate_key(key: str) -> str` raises `InvalidStorageKeyError` unless `KEY_PATTERN.fullmatch`.
- `@dataclass(frozen=True, slots=True) class StoredObject`: `key: str`, `byte_size: int`,
  `sha256: str` (64 lowercase hex).
- `class ReadableBinary(Protocol)`: `def read(self, size: int = -1, /) -> bytes`. `put` accepts
  it, so `BinaryIO`, `IO[bytes]`, `SpooledTemporaryFile` and `NamedTemporaryFile` all fit under
  strict mypy.
- Errors: `StorageError`; subclasses `InvalidStorageKeyError`, `ObjectAlreadyExistsError`,
  `ObjectNotFoundError`, `ObjectTooLargeError`, `StorageNotConfiguredError` (M2-05b maps it to
  `SERVICE_UNAVAILABLE` by type, not message). Messages are fixed strings: never the root, a
  path, a key or an OS error text (rule 6).
- **OS errors from storage operations** are turned into `StorageError("storage operation
  failed")`, raised **outside** the `except` block (so `__cause__` and `__context__` are both
  empty and no traceback carries the path). **Errors raised by the caller's `source`** propagate
  unchanged: the caller owns that stream.
- `class ObjectStorage(Protocol)`:
  - `@property backend_name -> str` (read-only, so an implementation may use a class constant);
  - `put(key: str, source: ReadableBinary, *, max_bytes: int) -> StoredObject`;
  - `open(key: str) -> IO[bytes]`: a plain method returning an already opened file, usable as
    a context manager (`with storage.open(key) as f:`); errors are raised at the call;
  - `exists(key: str) -> bool`;
  - no `delete`.

`local.py` — `LocalStorage(root: Path)`, `backend_name = "local"`
- The root is resolved once in `__init__` (it may be a symlink, as volumes often are).
  `open`/`exists` on a missing root behave as a missing object.
- Path: `root / kind / hex[:2] / hex`. The key is validated **before** any path is built; then
  `path.resolve()` must be relative to the resolved root, else `InvalidStorageKeyError`. This is
  defence in depth against bad keys, not against someone with write access to the root (named in
  a code comment).
- `put`:
  1. `validate`; `max_bytes < 1` → `ValueError` (a programming error, not a storage error).
  2. Existing final path → `ObjectAlreadyExistsError` (fast path; step 5 is the real guard).
  3. Create `root`, `root/kind`, `root/kind/xx` one level at a time with
     `mkdir(mode=0o750, exist_ok=True)` (`parents=True` would give intermediate directories the
     default mode). Open `<dir>/.tmp-<uuid4 hex>` with `O_WRONLY | O_CREAT | O_EXCL`, mode
     `0o600`. The temp name can never match `KEY_PATTERN`.
  4. Read from the source's current position (no seek) with
     `read(min(64 KiB, max_bytes + 1 - count))` until `b""` (short reads are legal), counting and
     hashing; so at most `max_bytes + 1` bytes are ever consumed. Past `max_bytes` →
     `ObjectTooLargeError`. `source.read` sits in its own `try`, separate from storage OS calls.
     Then `fsync` the file.
  5. `os.link(tmp, final)`: it fails if `final` exists, so two writers can never overwrite each
     other (`FileExistsError` → `ObjectAlreadyExistsError`). Then `fsync` the leaf directory
     (`O_RDONLY | O_DIRECTORY`). Newly created parent directories are not fsynced: acceptable,
     because an object is only referenced after the caller's DB commit.
  6. `finally`: unlink the temp file, whatever happened (including an exception from `source`).
- `open`: validated key, `open(path, "rb")`; `FileNotFoundError` → `ObjectNotFoundError`; any other
  `OSError` (`IsADirectoryError`, `PermissionError`, …) → `StorageError`.
- `exists`: validated key, `path.is_file()`.

`__init__.py` — `build_storage(settings: Settings) -> ObjectStorage`
- `local` → `LocalStorage(settings.local_media_root)`.
- `s3-compatible` → `StorageNotConfiguredError("s3-compatible storage is not implemented yet")`.
- Re-exports the public names from `base`.

## Tests (unit, `tmp_path`, no Docker; synthetic bytes only)
- Conformance: `s: ObjectStorage = LocalStorage(tmp_path)` (checked by mypy).
- `new_key` matches `KEY_PATTERN` and two calls differ.
- Round trip: `put` then `open` returns the same bytes; `byte_size` and `sha256` equal
  `len()` and `hashlib.sha256().hexdigest()` (lowercase, 64 chars); also an empty object, one
  spanning several chunks, a source that returns short reads, and a `SpooledTemporaryFile`.
- Invalid keys raise `InvalidStorageKeyError` in `put`, `open` and `exists`: `../x`,
  `imports/../../etc`, uppercase hex, a wrong kind, an absolute path, a NUL byte, a trailing
  newline, 31 and 33 hex characters, an empty string, a Bangla character, full-width digits.
- `put` on an existing key raises `ObjectAlreadyExistsError` and leaves the first object unchanged.
- **Race:** the final file appears after the fast-path check (created from inside a wrapping
  `source.read`): `ObjectAlreadyExistsError`, first content intact, no `.tmp-*` left.
- Oversize `put` (cap exactly reached passes; cap + 1 fails; at most cap + 1 bytes read) leaves
  no final file and no `.tmp-*` file; a `source` that raises mid-stream propagates its own
  exception unchanged and leaves nothing either.
- `open` and `exists` on a missing key: `ObjectNotFoundError` and `False`; on a missing root too.
  `open` on a key whose path is a directory → `StorageError` (not `ObjectNotFoundError`).
- Modes via `stat`: file `0o600`; `root/kind` and `root/kind/xx` `0o750` (under a umask of
  `0o022`).
- **OS errors don't leak (rule 6):** `os.open`, `os.fsync` and `os.link` monkeypatched to raise
  `OSError` whose message holds the path: a `StorageError` with no root, path or key in
  `str(exc)`, `__cause__ is None`, `__context__ is None`, and no temp file left.
- No message of any storage error contains the root, the path or the key.
- A symlinked root works, and objects land inside the real target.
- `build_storage`: `local` returns a `LocalStorage` on the configured root; `s3-compatible`
  raises `StorageNotConfiguredError`.
- Design §10.2: rule-1 fixtures (synthetic only) apply; no Unicode offsets are involved.

## Risks / open questions
- `os.link` needs a filesystem with hard links (ext4, btrfs, xfs and Docker named volumes on
  Linux all have them; some non-Linux bind mounts of the default `./var/media` may not). Without
  them `put` fails loudly with `StorageError` rather than overwriting; the S3 adapter is the
  answer there.
- Files are written by the container user (`campnet`, uid 10001); `backend` and `worker` use the
  same image and user, so `0o600` / `0o750` suffice.
- A process killed mid-`put` leaves a `.tmp-*` file in an object directory. Harmless (never a
  valid key); the future orphan-listing check must skip them.
- `open` returns a real file handle whose `name`/`repr` holds the path: callers never log it
  (noted in the `ObjectStorage.open` docstring).
- Also update `M2-implementation.md` Step 7 to point here for the refinements (`ReadableBinary`,
  `IO[bytes]`, `StorageNotConfiguredError`, `slots=True`).

## Outcome (2026-12-10)
- Built as planned: `app/storage/{__init__,base,local}.py` and
  `tests/unit/test_local_storage.py` (40 tests). Exceptions carry an `Error` suffix (ruff N818):
  `InvalidStorageKeyError`, `ObjectAlreadyExistsError`, `ObjectNotFoundError`,
  `ObjectTooLargeError`, `StorageNotConfiguredError`.
- The root itself is created with `parents=True` (its ancestors are outside storage); the
  levels below it one at a time with `0o750`.
- Advisor review of the diff: approve with changes; added the directory-fsync-after-link test
  (decision 2), a multi-chunk size-cap test, a leak check on the race path, and the notes above.
- Checks: ruff, strict mypy, 483 unit tests locally; full suite 795 passed, 1 skipped (existing)
  in the `backend-test` container. No settings, Compose or migration changes.
- Deferred as planned: S3 adapter, readiness check (M2-05b), `exports` kind (M5-03).
