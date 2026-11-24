"""Streaming JSON/JSONL parser (M2 plan step 3). Synthetic data only."""

import io
import json
from collections.abc import Iterator

import pytest

from app.ingestion import parsers
from app.ingestion.issues import FileErrorCode, ImportFileError, IssueCode, Severity
from app.ingestion.parsers import (
    ParsedRecord,
    canonical_json_sha256,
    count_jsonl_records,
    find_unstorable_text,
    iter_records,
    validate_json_array,
)
from app.models.imports import ImportFormat

# Bangla with combining marks, ZWJ/ZWNJ, emoji and Latin — synthetic text.
MIXED_TEXT = "ক্ষিপ্র‍তা ‌পরীক্ষা 🇧🇩👩🏽‍💻 test কাল্পনিক পোস্ট"
assert "‍" in MIXED_TEXT and "‌" in MIXED_TEXT  # guard against editors stripping them

RECORDS: list[dict[str, object]] = [
    {"postId": "9000000000000001", "text": MIXED_TEXT, "likes": 3, "score": 0.1},
    {"postId": "9000000000000002", "text": "", "big": 12345678901234567890, "nested": [1, {}]},
    {"postId": "9000000000000003", "user": {"id": "9100000000000001", "name": MIXED_TEXT}},
]


def _json_bytes(records: list[object]) -> bytes:
    return json.dumps(records, ensure_ascii=False, indent=2).encode()


def _jsonl_bytes(records: list[object]) -> bytes:
    return b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in records)


def _parse(data: bytes, fmt: ImportFormat) -> list[ParsedRecord]:
    return list(iter_records(io.BytesIO(data), fmt))


def _codes(records: list[ParsedRecord]) -> list[IssueCode | None]:
    return [r.issue.code if r.issue else None for r in records]


# --- both formats ---------------------------------------------------------------------------


def test_json_and_jsonl_yield_identical_payloads_and_hashes() -> None:
    from_json = _parse(_json_bytes(list(RECORDS)), ImportFormat.JSON)
    from_jsonl = _parse(_jsonl_bytes(list(RECORDS)), ImportFormat.JSONL)
    assert [r.payload for r in from_json] == RECORDS
    assert [r.payload for r in from_jsonl] == RECORDS
    assert [canonical_json_sha256(r.payload) for r in from_json] == [
        canonical_json_sha256(r.payload) for r in from_jsonl
    ]
    assert [r.index for r in from_json] == [0, 1, 2]
    assert [r.line_number for r in from_json] == [None, None, None]
    assert [r.line_number for r in from_jsonl] == [1, 2, 3]
    assert all(r.issue is None for r in from_json + from_jsonl)


@pytest.mark.parametrize("fmt", list(ImportFormat))
def test_unicode_survives_exactly(fmt: ImportFormat) -> None:
    data = _json_bytes(list(RECORDS)) if fmt is ImportFormat.JSON else _jsonl_bytes(list(RECORDS))
    payload = _parse(data, fmt)[0].payload
    assert payload is not None
    text = payload["text"]
    assert isinstance(text, str)
    assert text.encode("utf-8") == MIXED_TEXT.encode("utf-8")


@pytest.mark.parametrize("fmt", list(ImportFormat))
def test_escaped_and_raw_unicode_are_equal(fmt: ImportFormat) -> None:
    escaped = json.dumps([{"text": MIXED_TEXT}], ensure_ascii=True)  # \\uXXXX incl. pairs
    data = (escaped if fmt is ImportFormat.JSON else escaped[1:-1] + "\n").encode()
    assert _parse(data, fmt)[0].payload == {"text": MIXED_TEXT}


@pytest.mark.parametrize("fmt", list(ImportFormat))
def test_leading_bom_is_tolerated(fmt: ImportFormat) -> None:
    data = _json_bytes(list(RECORDS)) if fmt is ImportFormat.JSON else _jsonl_bytes(list(RECORDS))
    assert [r.payload for r in _parse(b"\xef\xbb\xbf" + data, fmt)] == RECORDS


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ([1, 2], IssueCode.NOT_AN_OBJECT),
        ("text", IssueCode.NOT_AN_OBJECT),
        (None, IssueCode.NOT_AN_OBJECT),
        ({"text": "a\x00b"}, IssueCode.UNSUPPORTED_NULL_CHARACTER),
        ({"a\x00": "key with NUL"}, IssueCode.UNSUPPORTED_NULL_CHARACTER),
        ({"deep": [{"x": ["\x00"]}]}, IssueCode.UNSUPPORTED_NULL_CHARACTER),
        ({"text": "\ud800"}, IssueCode.INVALID_UNICODE),
        ({"\udc00": 1}, IssueCode.INVALID_UNICODE),
    ],
)
@pytest.mark.parametrize("fmt", list(ImportFormat))
def test_unreadable_or_unstorable_records_are_rejected(
    fmt: ImportFormat, value: object, code: IssueCode
) -> None:
    # ensure_ascii=True writes NUL and surrogates as \\u escapes, as real exports would.
    rows = [value, {"ok": True}]
    data = (
        json.dumps(rows).encode()
        if fmt is ImportFormat.JSON
        else b"".join(json.dumps(r).encode() + b"\n" for r in rows)
    )
    records = _parse(data, fmt)
    assert _codes(records) == [code, None]
    assert records[0].payload is None
    assert records[0].issue is not None and records[0].issue.severity is Severity.ERROR
    assert records[1].payload == {"ok": True} and records[1].index == 1


def test_lone_surrogate_is_not_silently_replaced() -> None:
    """A lone surrogate escape must be rejected, never replaced (as ijson's C backend did)."""
    records = _parse(b'[{"text": "\\ud800"}]', ImportFormat.JSON)
    assert _codes(records) == [IssueCode.INVALID_UNICODE]


# --- JSON arrays ----------------------------------------------------------------------------


def test_validate_json_array_counts_elements() -> None:
    assert validate_json_array(io.BytesIO(_json_bytes([{}, [], 1, "x", None, True]))) == 6
    assert validate_json_array(io.BytesIO(b"[]")) == 0
    assert validate_json_array(io.BytesIO(b'\xef\xbb\xbf[{"a": [1, 2]}]')) == 1


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"", FileErrorCode.INVALID_JSON),
        (b"   ", FileErrorCode.INVALID_JSON),
        (b'[{"a": 1}', FileErrorCode.INVALID_JSON),  # never closes
        (b'[{"a": "]}', FileErrorCode.INVALID_JSON),  # unterminated string
        (b'[{"a": 1},]', FileErrorCode.INVALID_JSON),  # trailing comma
        (b"[1,,2]", FileErrorCode.INVALID_JSON),  # empty element
        (b"[,1]", FileErrorCode.INVALID_JSON),
        (b"[1] [2]", FileErrorCode.INVALID_JSON),  # content after the array
        (b"[1]\xc2\xa0", FileErrorCode.INVALID_JSON),  # NBSP is not JSON whitespace
        (b"\xc2\xa0[1]", FileErrorCode.NOT_A_JSON_ARRAY),
        (b'{"a": 1}', FileErrorCode.NOT_A_JSON_ARRAY),
        (b'"text"', FileErrorCode.NOT_A_JSON_ARRAY),
        (b"\xff\xfe[\x00]\x00", FileErrorCode.INVALID_ENCODING),  # UTF-16 LE with BOM
        (b"\xfe\xff\x00[\x00]", FileErrorCode.INVALID_ENCODING),  # UTF-16 BE with BOM
        (b"[\x00{\x00}\x00]\x00", FileErrorCode.INVALID_ENCODING),  # UTF-16 LE, no BOM
    ],
)
def test_validate_json_array_rejects_bad_files(data: bytes, code: FileErrorCode) -> None:
    with pytest.raises(ImportFileError) as excinfo:
        validate_json_array(io.BytesIO(data))
    assert excinfo.value.code is code
    assert str(excinfo.value) == code.value  # safe to log: the code only


def test_validate_json_array_limits_record_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parsers, "MAX_RECORDS_PER_IMPORT", 3)
    assert validate_json_array(io.BytesIO(b"[{},{},{}]")) == 3
    with pytest.raises(ImportFileError) as excinfo:
        validate_json_array(io.BytesIO(b"[{},{},{},{}]"))
    assert excinfo.value.code is FileErrorCode.TOO_MANY_RECORDS


def test_default_record_limit() -> None:
    data = b"[" + b",".join([b"{}"] * 100_001) + b"]"
    with pytest.raises(ImportFileError) as excinfo:
        validate_json_array(io.BytesIO(data))
    assert excinfo.value.code is FileErrorCode.TOO_MANY_RECORDS


# Bad values with intact grammar: a rejected record in both formats.
VALUE_ERRORS = [
    b"NaN",
    b"-Infinity",
    b"1e400",
    b"-1e400",
    b'{"a": ' + b"9" * 5000 + b"}",  # over Python's int digit limit
]
# Grammar errors: a rejected line in JSONL; the whole file in a JSON array, because they can
# move element boundaries.
GRAMMAR_ERRORS = [
    b"+1",
    b"-.5",
    b"1.e5",
    b"01",
    "\u09eb".encode(),  # a bare Bangla digit: must not become the integer 5
    "\uff15".encode(),  # fullwidth digit
    b"nan",
    b"true1",
    b'{"a": 1} {"b": 2}',  # missing comma
    b'{"a":\xc2\xa01}',  # NBSP inside the element
    b'{"a": "tab\there"}',  # raw control character in a string
    b"}",
]


def _three(fmt: ImportFormat, element: bytes) -> bytes:
    good = b'{"ok": 1}'
    if fmt is ImportFormat.JSON:
        return b"[" + good + b", " + element + b", " + good + b"]"
    return good + b"\n" + element + b"\n" + good + b"\n"


@pytest.mark.parametrize("element", VALUE_ERRORS)
@pytest.mark.parametrize("fmt", list(ImportFormat))
def test_bad_values_are_rejected_records_in_both_formats(fmt: ImportFormat, element: bytes) -> None:
    data = _three(fmt, element)
    if fmt is ImportFormat.JSON:
        assert validate_json_array(io.BytesIO(data)) == 3
    records = _parse(data, fmt)
    assert _codes(records) == [None, IssueCode.INVALID_JSON, None]
    assert [r.index for r in records] == [0, 1, 2]


@pytest.mark.parametrize("element", GRAMMAR_ERRORS)
def test_grammar_errors_are_rejected_lines_in_jsonl(element: bytes) -> None:
    records = _parse(_three(ImportFormat.JSONL, element), ImportFormat.JSONL)
    assert _codes(records) == [None, IssueCode.INVALID_JSON, None]


@pytest.mark.parametrize("element", GRAMMAR_ERRORS)
def test_grammar_errors_fail_a_json_array(element: bytes) -> None:
    data = _three(ImportFormat.JSON, element)
    for run in (validate_json_array, lambda s: list(iter_records(s, ImportFormat.JSON))):
        with pytest.raises(ImportFileError) as excinfo:
            run(io.BytesIO(data))
        assert excinfo.value.code is FileErrorCode.INVALID_JSON


@pytest.mark.parametrize(
    "data",
    [
        # A stray quote shifts the scanner's string state: elements 1-2 would merge.
        b'[{"id":"1","t":"5" tall"}, {"id":"2"}, {"id":"3","t":"6" wide"}, {"id":"4"}]',
        # A missing comma joins two records into one element.
        b'[{"id":"1"} {"id":"2"}, {"id":"3"}]',
    ],
)
def test_records_are_never_merged_silently(data: bytes) -> None:
    with pytest.raises(ImportFileError) as excinfo:
        validate_json_array(io.BytesIO(data))
    assert excinfo.value.code is FileErrorCode.INVALID_JSON


@pytest.mark.parametrize("fmt", list(ImportFormat))
def test_records_have_the_same_size_limit_in_both_formats(
    fmt: ImportFormat, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(parsers, "MAX_RECORD_BYTES", 16)
    exactly = b'{"a": "1234567"}'  # 16 bytes: allowed
    big = b'{"a": "' + b"x" * 200 + b'"}'
    rows = [exactly, big, b'{"b": 1}']
    data = (
        b"[" + b",\n  ".join(rows) + b"\n]"
        if fmt is ImportFormat.JSON
        else b"".join(r + b"\n" for r in rows)
    )
    records = _parse(data, fmt)
    assert _codes(records) == [None, IssueCode.RECORD_TOO_LARGE, None]
    assert records[2].payload == {"b": 1}


@pytest.mark.parametrize("fmt", list(ImportFormat))
def test_nesting_depth_limit(fmt: ImportFormat) -> None:
    ok = b'{"a": ' + b"[" * 511 + b"]" * 511 + b"}"  # depth 512
    deep = b'{"a": ' + b"[" * 512 + b"]" * 512 + b"}"  # depth 513
    rows = [ok, deep]
    data = b"[" + b",".join(rows) + b"]" if fmt is ImportFormat.JSON else b"\n".join(rows)
    assert _codes(_parse(data, fmt)) == [None, IssueCode.NESTING_TOO_DEEP]


@pytest.mark.parametrize("fmt", list(ImportFormat))
def test_very_deep_nesting_is_cheap(fmt: ImportFormat) -> None:
    """ijson needed GBs for this; the scanner keeps one integer per element."""
    deep = b'{"x": ' + b"[" * 100_000 + b"]" * 100_000 + b"}"
    data = b"[" + deep + b"]" if fmt is ImportFormat.JSON else deep
    if fmt is ImportFormat.JSON:
        assert validate_json_array(io.BytesIO(data)) == 1
    assert _codes(_parse(data, fmt)) == [IssueCode.NESTING_TOO_DEEP]


def test_strings_with_structural_characters_do_not_split_elements() -> None:
    tricky = [
        {"t": 'a",]}[{,'},
        {"t": "back\\slash\\", "u": '\\"'},
        {"t": 'escaped "quote", ] then } and ,'},
        {MIXED_TEXT: ["]", "[", "{", "}", ","]},
    ]
    data = json.dumps(tricky, ensure_ascii=False).encode()
    assert validate_json_array(io.BytesIO(data)) == 4
    assert [r.payload for r in _parse(data, ImportFormat.JSON)] == tricky


@pytest.mark.parametrize("chunk_bytes", [1, 2, 3, 5, 7, 64 * 1024])
@pytest.mark.parametrize("fmt", list(ImportFormat))
def test_chunk_boundaries_do_not_matter(
    fmt: ImportFormat, chunk_bytes: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(parsers, "_CHUNK_BYTES", chunk_bytes)
    rows: list[object] = [*RECORDS, {"t": 'q\\"x]', MIXED_TEXT: "k"}]
    data = b"\xef\xbb\xbf" + (
        _json_bytes(rows)
        if fmt is ImportFormat.JSON
        else _jsonl_bytes(rows).replace(b"\n", b"\r\n")
    )
    assert [r.payload for r in _parse(data, fmt)] == rows


def test_prepass_count_matches_records_on_a_mixed_file() -> None:
    data = b'[{"a": 1}, [1], "x", {"b": NaN}, {"c": "\\u0000"}, {"d": "\xff"}, {}]'
    records = _parse(data, ImportFormat.JSON)
    assert validate_json_array(io.BytesIO(data)) == len(records) == 7
    assert _codes(records) == [
        None,
        IssueCode.NOT_AN_OBJECT,
        IssueCode.NOT_AN_OBJECT,
        IssueCode.INVALID_JSON,
        IssueCode.UNSUPPORTED_NULL_CHARACTER,
        IssueCode.INVALID_UTF8,
        None,
    ]


def test_malformed_array_never_yields_a_silent_partial_import() -> None:
    records = iter_records(io.BytesIO(b'[{"a": 1}, {"b": '), ImportFormat.JSON)
    with pytest.raises(ImportFileError) as excinfo:
        list(records)
    assert excinfo.value.code is FileErrorCode.INVALID_JSON


def test_duplicate_keys_keep_the_last_value_like_json_loads() -> None:
    data = b'[{"a": 1, "a": 2}]'
    assert _parse(data, ImportFormat.JSON)[0].payload == json.loads(data)[0] == {"a": 2}


# --- JSONL ----------------------------------------------------------------------------------


def test_jsonl_blank_lines_are_skipped_but_counted_as_lines() -> None:
    data = b'\n{"a": 1}\r\n   \n\t\n{"b": 2}'  # CRLF, whitespace-only lines, no final newline
    records = _parse(data, ImportFormat.JSONL)
    assert [(r.index, r.line_number, r.payload) for r in records] == [
        (0, 2, {"a": 1}),
        (1, 5, {"b": 2}),
    ]
    assert count_jsonl_records(io.BytesIO(data)) == 2


def test_jsonl_bad_lines_become_rejected_records() -> None:
    data = b"".join(
        [
            b'{"ok": 1}\n',
            b"{not json\n",
            b'{"a": "\xff"}\n',
            b"[1, 2]\n",
            b'{"x": NaN}\n',
            b'{"x": 1e400}\n',
            b'{"ok": 2}\n',
        ]
    )
    records = _parse(data, ImportFormat.JSONL)
    assert _codes(records) == [
        None,
        IssueCode.INVALID_JSON,
        IssueCode.INVALID_UTF8,
        IssueCode.NOT_AN_OBJECT,
        IssueCode.INVALID_JSON,
        IssueCode.INVALID_JSON,
        None,
    ]
    assert [r.index for r in records] == list(range(7))
    assert [r.line_number for r in records] == list(range(1, 8))
    assert count_jsonl_records(io.BytesIO(data)) == 7


def test_jsonl_oversized_line_is_rejected_and_parsing_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(parsers, "MAX_RECORD_BYTES", 16)
    exactly = b'{"a": "1234567"}'  # 16 bytes: allowed
    assert len(exactly) == 16
    data = exactly + b"\n" + b'{"a": "' + b"x" * 200 + b'"}\n' + b'{"b": 1}\n' + b"y" * 40
    records = _parse(data, ImportFormat.JSONL)
    assert _codes(records) == [None, IssueCode.RECORD_TOO_LARGE, None, IssueCode.RECORD_TOO_LARGE]
    assert [r.line_number for r in records] == [1, 2, 3, 4]
    assert records[2].payload == {"b": 1}
    assert count_jsonl_records(io.BytesIO(data)) == 4


@pytest.mark.parametrize(
    ("first_line", "expected"),
    [
        (b'{"a": "1234567"}', None),  # exactly MAX bytes after the BOM
        (b'{"a": "1234567"}\r', None),  # exactly MAX bytes plus CRLF
        (b'{"a": "12345678"}', IssueCode.RECORD_TOO_LARGE),  # MAX + 1
    ],
)
def test_bom_does_not_count_toward_the_first_line(
    first_line: bytes, expected: IssueCode | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(parsers, "MAX_RECORD_BYTES", 16)
    data = b"\xef\xbb\xbf" + first_line + b'\n{"b": 1}\n'
    records = _parse(data, ImportFormat.JSONL)
    assert _codes(records) == [expected, None]
    assert [r.line_number for r in records] == [1, 2]


def test_jsonl_utf16_file_is_refused() -> None:
    data = '{"a": 1}\n'.encode("utf-16")
    with pytest.raises(ImportFileError) as excinfo:
        count_jsonl_records(io.BytesIO(data))
    assert excinfo.value.code is FileErrorCode.INVALID_ENCODING


def test_negative_zero_parses_as_negative_zero() -> None:
    """Documented: jsonb stores -0.0 as 0.0; the hash is taken from the parsed value."""
    record = _parse(b'{"x": -0.0}\n', ImportFormat.JSONL)[0]
    assert record.payload == {"x": -0.0}
    assert canonical_json_sha256(record.payload) != canonical_json_sha256({"x": 0.0})


def test_count_jsonl_records_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parsers, "MAX_RECORDS_PER_IMPORT", 2)
    with pytest.raises(ImportFileError) as excinfo:
        count_jsonl_records(io.BytesIO(b"{}\n{}\n\n{}\n"))
    assert excinfo.value.code is FileErrorCode.TOO_MANY_RECORDS


# --- streaming ------------------------------------------------------------------------------


class _EndlessStream:
    """A stream that never ends: proves the parsers don't read the whole file first."""

    def __init__(self, head: bytes, unit: bytes) -> None:
        self._buffer = head
        self._unit = unit

    def _fill(self, n: int) -> None:
        while len(self._buffer) < n:
            self._buffer += self._unit * 64

    def read(self, size: int = -1) -> bytes:
        n = size if size > 0 else 4096
        self._fill(n)
        data, self._buffer = self._buffer[:n], self._buffer[n:]
        return data

    def readline(self, size: int = -1) -> bytes:
        self._fill(len(self._unit) * 2)
        end = self._buffer.index(b"\n") + 1
        if 0 < size < end:
            end = size
        line, self._buffer = self._buffer[:end], self._buffer[end:]
        return line


@pytest.mark.parametrize(
    ("fmt", "head", "unit"),
    [
        (ImportFormat.JSON, b"[", b'{"a": 1},'),
        (ImportFormat.JSONL, b"", b'{"a": 1}\n'),
    ],
)
def test_iter_records_is_lazy(fmt: ImportFormat, head: bytes, unit: bytes) -> None:
    stream = _EndlessStream(head, unit)
    records: Iterator[ParsedRecord] = iter_records(stream, fmt)  # type: ignore[arg-type]
    first = [next(records) for _ in range(3)]
    assert [r.payload for r in first] == [{"a": 1}] * 3


def test_large_files_parse_in_both_formats() -> None:
    rows: list[object] = [{"postId": str(i), "text": MIXED_TEXT} for i in range(20_000)]
    jsonl = _jsonl_bytes(rows)
    assert count_jsonl_records(io.BytesIO(jsonl)) == 20_000
    assert sum(1 for _ in iter_records(io.BytesIO(jsonl), ImportFormat.JSONL)) == 20_000
    array = _json_bytes(rows)
    assert validate_json_array(io.BytesIO(array)) == 20_000
    assert sum(1 for _ in iter_records(io.BytesIO(array), ImportFormat.JSON)) == 20_000


# --- helpers --------------------------------------------------------------------------------


def test_canonical_hash_ignores_key_order_and_whitespace() -> None:
    assert canonical_json_sha256({"a": 1, "b": [MIXED_TEXT]}) == canonical_json_sha256(
        {"b": [MIXED_TEXT], "a": 1}
    )
    assert canonical_json_sha256({"a": 1}) != canonical_json_sha256({"a": 1.0})
    assert canonical_json_sha256({"a": "x"}) != canonical_json_sha256({"a": "y"})


def test_find_unstorable_text_accepts_normal_text() -> None:
    assert find_unstorable_text({"t": MIXED_TEXT, "n": [1, 2.5, None, True]}) is None


@pytest.mark.parametrize("fmt", [ImportFormat.JSON, ImportFormat.JSONL])
def test_byte_size_is_the_records_bytes_not_its_characters(fmt: ImportFormat) -> None:
    compact = [json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode() for r in RECORDS]
    data = b"[" + b",".join(compact) + b"]" if fmt is ImportFormat.JSON else b"\n".join(compact)
    parsed = _parse(data, fmt)
    assert [r.byte_size for r in parsed] == [len(raw) for raw in compact]
    assert len(compact[0]) > len(compact[0].decode())  # Bangla and emoji take several bytes


def test_a_rejected_record_has_no_size() -> None:
    (record,) = _parse(b"not json\n", ImportFormat.JSONL)
    assert record.payload is None and record.byte_size == 0
