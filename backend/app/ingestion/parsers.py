"""Streaming parsers for JSON-array and JSONL exports (M2 plan step 3).

Both formats decode every record with the same function: strict ``json.loads`` on the record's
own bytes. So a record gets the same payload, hash and issues whether it came from a JSON array
or a JSONL line.

- **JSONL:** each non-blank line is one record.
- **JSON array:** a small byte scanner finds where each top-level element starts and ends. It
  tracks strings, escapes and nesting with an integer counter. It never builds the value, so
  memory stays bounded (about 2 x ``MAX_RECORD_BYTES``) whatever the nesting depth. JSON
  structure bytes are ASCII and never occur inside a UTF-8 multi-byte sequence, so scanning
  bytes is safe.

  (ijson was tried and dropped: its pure-Python backend accepts non-JSON such as ``+1``, ``.5``,
  Unicode digits and ``-1e400``, and uses memory per nesting level; its C backend turns lone
  surrogates into ``"?"``.)
- **Whole-file problems raise ``ImportFileError``:** a UTF-16/32 file, a file that isn't one
  JSON array, broken array structure (unterminated, a trailing comma, content after ``]``), too
  many records. The pre-passes find these before anything is written.
- **Per-record problems** yield a ``ParsedRecord`` with ``payload=None`` and an ``Issue``. No
  record is ever dropped silently (design §4.1). These include values PostgreSQL ``jsonb``
  can't store (``\\u0000``, lone surrogates) and nesting deeper than ``MAX_NESTING_DEPTH``.
- **A JSON grammar error inside an array element fails the whole file** (``INVALID_JSON``). A
  stray quote or a missing comma can move the element boundaries the scanner finds, which would
  merge neighbouring records into one rejected record. Only problems that can't move a boundary
  are per-record in arrays: invalid UTF-8, too large, too deep, non-finite numbers, over-long
  integers, not an object, NUL or surrogates. In JSONL every problem is per-record, because line
  boundaries never depend on content. (An element over ``MAX_NESTING_DEPTH`` isn't decoded, so a
  grammar error inside it is reported only as ``nesting_too_deep``.)
- **The record size limit applies to a record's bytes as written**, including indentation inside
  a pretty-printed element.
- **Hashes:** ``payload_sha256`` is computed from the parsed value at import time. The ``jsonb``
  copy may print some numbers differently (``-0.0`` becomes ``0.0``; large floats come back as
  integers). The stored original file stays the authority.
"""

import codecs
import hashlib
import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import NoReturn, Protocol

from app.ingestion.issues import FileErrorCode, ImportFileError, Issue, IssueCode, Severity
from app.models.imports import ImportFormat

MAX_RECORD_BYTES = 1 << 20  # per record, in both formats
MAX_RECORDS_PER_IMPORT = 100_000
MAX_NESTING_DEPTH = 512  # PostgreSQL jsonb and json.loads both have stack limits
_CHUNK_BYTES = 64 * 1024

_JSON_WHITESPACE = b" \t\r\n"
_NON_WHITESPACE = re.compile(rb"[^ \t\r\n]")
_STRUCTURAL = re.compile(rb'[\[\]{}",]')  # bytes that matter outside strings
_STRING_END = re.compile(rb'["\\]')  # bytes that matter inside strings
_DEPTH_TOKENS = re.compile(rb'["\\\[\]{}]')
_QUOTE, _BACKSLASH, _COMMA = ord('"'), ord("\\"), ord(",")
_OPEN = frozenset(b"[{")
_LBRACKET, _RBRACKET, _RBRACE = ord("["), ord("]"), ord("}")
_FOREIGN_BOMS = (
    codecs.BOM_UTF32_LE,
    codecs.BOM_UTF32_BE,
    codecs.BOM_UTF16_LE,
    codecs.BOM_UTF16_BE,
)


class ByteReader(Protocol):
    """All the parsers need from a stream: open files, storage handles, wrapping readers."""

    def read(self, size: int = -1, /) -> bytes: ...


@dataclass(frozen=True)
class ParsedRecord:
    index: int  # 0-based position among records
    line_number: int | None  # 1-based physical line (JSONL only)
    payload: dict[str, object] | None  # None when the record can't be read or stored
    issue: Issue | None
    # Bytes of the record as read, for sizing a chunk. 0 for a rejected record: no payload is kept.
    byte_size: int = 0


def canonical_json_sha256(payload: object) -> str:
    """SHA-256 of a canonical serialization: identical for identical values in any format."""
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def find_unstorable_text(value: object) -> IssueCode | None:
    """First reason PostgreSQL jsonb can't store ``value``, or None. Checks keys and values."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str):
            if "\x00" in item:
                return IssueCode.UNSUPPORTED_NULL_CHARACTER
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:  # lone surrogate
                return IssueCode.INVALID_UNICODE
    return None


def nesting_depth(raw: bytes) -> int:
    """Maximum ``[``/``{`` nesting outside strings. Linear time; never builds the value."""
    depth = deepest = 0
    in_string = False
    skip = -1  # position escaped by a preceding backslash
    for match in _DEPTH_TOKENS.finditer(raw):
        pos = match.start()
        if pos == skip:
            continue
        byte = raw[pos]
        if in_string:
            if byte == _BACKSLASH:
                skip = pos + 1
            elif byte == _QUOTE:
                in_string = False
        elif byte == _QUOTE:
            in_string = True
        elif byte in _OPEN:
            depth += 1
            deepest = max(deepest, depth)
        elif byte != _BACKSLASH:
            depth = max(depth - 1, 0)
    return deepest


# --- decoding one record (shared by both formats) -------------------------------------------


def _rejected(index: int, line_number: int | None, code: IssueCode) -> ParsedRecord:
    return ParsedRecord(index, line_number, None, Issue(code, Severity.ERROR))


def _reject_constant(_name: str) -> NoReturn:
    raise ValueError("non-finite number")  # NaN / Infinity: not JSON, and jsonb rejects them


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):  # e.g. 1e400 or -1e400
        raise ValueError("non-finite number")
    return value


def _decode_record(
    index: int, line_number: int | None, raw: bytes | None, *, in_array: bool
) -> ParsedRecord:
    """One record from its own bytes; ``raw=None`` means it exceeded ``MAX_RECORD_BYTES``.

    ``in_array``: a grammar error raises ``ImportFileError(INVALID_JSON)`` instead of rejecting
    the record, because in a JSON array it may have moved the element boundaries.
    """
    if raw is None:
        return _rejected(index, line_number, IssueCode.RECORD_TOO_LARGE)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return _rejected(index, line_number, IssueCode.INVALID_UTF8)
    if nesting_depth(raw) > MAX_NESTING_DEPTH:
        return _rejected(index, line_number, IssueCode.NESTING_TOO_DEEP)
    try:
        # Strict: only JSON whitespace, ASCII-digit numbers, no NaN/Infinity, no control
        # characters in strings; ints longer than Python's digit limit raise ValueError.
        value = json.loads(text, parse_constant=_reject_constant, parse_float=_finite_float)
    except json.JSONDecodeError:
        if in_array:
            _invalid_json()
        return _rejected(index, line_number, IssueCode.INVALID_JSON)
    except ValueError, RecursionError:
        # Raised by our parse hooks or int(): the value is bad, the grammar (and so the record's
        # boundaries) is fine.
        return _rejected(index, line_number, IssueCode.INVALID_JSON)
    if not isinstance(value, dict):
        return _rejected(index, line_number, IssueCode.NOT_AN_OBJECT)
    problem = find_unstorable_text(value)
    if problem is not None:
        return _rejected(index, line_number, problem)
    return ParsedRecord(index, line_number, value, None, len(raw))


# --- reading --------------------------------------------------------------------------------


def _chunks(stream: ByteReader) -> Iterator[bytes]:
    """The file's bytes in chunks, after removing a UTF-8 BOM and refusing UTF-16/32."""
    head = b""
    while len(head) < 4:  # short reads are allowed: loop until 4 bytes or EOF
        more = stream.read(4 - len(head))
        if not more:
            break
        head += more
    if head.startswith(codecs.BOM_UTF8):
        head = head[len(codecs.BOM_UTF8) :]
    # A NUL in the first bytes means UTF-16/32 without a BOM. A raw NUL later in the file is
    # invalid JSON in that record only.
    elif head.startswith(_FOREIGN_BOMS) or b"\x00" in head:
        raise ImportFileError(FileErrorCode.INVALID_ENCODING)
    if head:
        yield head
    while chunk := stream.read(_CHUNK_BYTES):
        yield chunk


# --- JSON arrays ----------------------------------------------------------------------------

_START, _FIRST, _NEXT, _ELEMENT, _END = range(5)


def _invalid_json() -> NoReturn:
    raise ImportFileError(FileErrorCode.INVALID_JSON)


def _iter_array_elements(chunks: Iterator[bytes]) -> Iterator[bytes | None]:
    """Each top-level element's bytes, or None for an element over ``MAX_RECORD_BYTES``."""
    state = _START
    depth = 0
    in_string = escaped = oversized = False
    element = bytearray()

    def take(piece: bytes) -> None:
        nonlocal oversized
        if oversized:
            return
        element.extend(piece)
        if len(element) > 2 * MAX_RECORD_BYTES:  # bound memory; trailing whitespace is slack
            oversized = True
            element.clear()

    def finish() -> bytes | None:
        nonlocal oversized
        raw = bytes(element).rstrip(_JSON_WHITESPACE)
        too_large = oversized or len(raw) > MAX_RECORD_BYTES
        element.clear()
        oversized = False
        return None if too_large else raw

    for chunk in chunks:
        i, n = 0, len(chunk)
        while i < n:
            if state == _ELEMENT:
                if in_string:
                    if escaped:  # the byte after a backslash, possibly in a new chunk
                        take(chunk[i : i + 1])
                        escaped = False
                        i += 1
                        continue
                    match = _STRING_END.search(chunk, i)
                    if match is None:
                        take(chunk[i:])
                        break
                    j = match.start()
                    take(chunk[i : j + 1])
                    if chunk[j] == _BACKSLASH:
                        escaped = True
                    else:
                        in_string = False
                    i = j + 1
                    continue
                match = _STRUCTURAL.search(chunk, i)
                if match is None:
                    take(chunk[i:])
                    break
                j = match.start()
                byte = chunk[j]
                if byte == _QUOTE:
                    take(chunk[i : j + 1])
                    in_string = True
                elif byte in _OPEN:
                    take(chunk[i : j + 1])
                    depth += 1
                elif byte == _RBRACE or depth > 0:
                    # Closing brackets and commas inside the element. A stray "}" at depth 0
                    # stays in the element, and json.loads rejects the record.
                    take(chunk[i : j + 1])
                    if byte != _COMMA:
                        depth = max(depth - 1, 0)
                else:  # "," or "]" at depth 0 ends the element
                    take(chunk[i:j])
                    yield finish()
                    state = _NEXT if byte == _COMMA else _END
                i = j + 1
                continue
            match = _NON_WHITESPACE.search(chunk, i)
            if match is None:
                break
            i = match.start()
            byte = chunk[i]
            if state == _START:
                if byte != _LBRACKET:
                    raise ImportFileError(FileErrorCode.NOT_A_JSON_ARRAY)
                state = _FIRST
                i += 1
            elif state == _FIRST and byte == _RBRACKET:
                state = _END
                i += 1
            elif state == _END or byte == _COMMA or (state == _NEXT and byte == _RBRACKET):
                _invalid_json()  # content after "]", an empty element or a trailing comma
            else:
                state = _ELEMENT
    if state != _END:  # empty file, or the array never closes
        _invalid_json()


def validate_json_array(stream: ByteReader) -> int:
    """Pre-pass over the whole file: check it is one valid JSON array; return its length.

    Decodes every element, so a grammar error anywhere fails here, before anything is written.
    """
    count = 0
    for raw in _iter_array_elements(_chunks(stream)):
        _decode_record(count, None, raw, in_array=True)
        count += 1
        if count > MAX_RECORDS_PER_IMPORT:
            raise ImportFileError(FileErrorCode.TOO_MANY_RECORDS)
    return count


def _iter_json_array(stream: ByteReader) -> Iterator[ParsedRecord]:
    for index, raw in enumerate(_iter_array_elements(_chunks(stream))):
        yield _decode_record(index, None, raw, in_array=True)


# --- JSONL ----------------------------------------------------------------------------------


def _iter_lines(chunks: Iterator[bytes]) -> Iterator[tuple[int, bytes | None]]:
    """(line_number, content without line ending), content None when the line is too long."""
    line_number = 0
    line = bytearray()
    oversized = False

    def content() -> bytes | None:
        raw = bytes(line).removesuffix(b"\r")
        return None if oversized or len(raw) > MAX_RECORD_BYTES else raw

    for chunk in chunks:
        start = 0
        while True:
            newline = chunk.find(b"\n", start)
            piece = chunk[start:] if newline < 0 else chunk[start:newline]
            if not oversized:
                line.extend(piece)
                if len(line) > MAX_RECORD_BYTES + 1:  # +1: a trailing "\r"
                    oversized = True
                    line.clear()
            if newline < 0:
                break
            line_number += 1
            yield line_number, content()
            line.clear()
            oversized = False
            start = newline + 1
    if line or oversized:  # last line without a final newline
        yield line_number + 1, content()


def _is_blank(content: bytes | None) -> bool:
    return content is not None and not content.strip(_JSON_WHITESPACE)


def count_jsonl_records(stream: ByteReader) -> int:
    """Pre-pass: the number of non-blank lines (each becomes one raw record)."""
    count = 0
    for _, content in _iter_lines(_chunks(stream)):
        if not _is_blank(content):
            count += 1
            if count > MAX_RECORDS_PER_IMPORT:
                raise ImportFileError(FileErrorCode.TOO_MANY_RECORDS)
    return count


def _iter_jsonl(stream: ByteReader) -> Iterator[ParsedRecord]:
    index = 0
    for line_number, content in _iter_lines(_chunks(stream)):
        if _is_blank(content):
            continue  # blank line: not a record
        yield _decode_record(index, line_number, content, in_array=False)
        index += 1


# --- entry point ----------------------------------------------------------------------------


def iter_records(stream: ByteReader, fmt: ImportFormat) -> Iterator[ParsedRecord]:
    """Yield every record in file order, lazily. Run the matching pre-pass first."""
    if fmt is ImportFormat.JSON:
        return _iter_json_array(stream)
    return _iter_jsonl(stream)
