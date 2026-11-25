"""The committed synthetic export files (M2-04d). No database.

Includes the rule-1 guard (AGENTS.md): a fixture with a real-looking host or ID fails here.
"""

import re
from urllib.parse import urlsplit

import pytest

from app.ingestion.issues import IssueCode
from app.ingestion.parsers import (
    ParsedRecord,
    canonical_json_sha256,
    count_jsonl_records,
    iter_records,
    validate_json_array,
)
from app.models.imports import ImportFormat
from tests.support.apify_records import MIXED_TEXT
from tests.support.fixtures import EDGE_CASES, FIXTURES, SMALL_JSON, SMALL_JSONL, open_fixture

MARKER = "কাল্পনিক পোস্ট"
ID_KEYS = {"postId", "id", "facebookId"}
URL = re.compile(r"https?://[^\s\"']+")
ALL = [SMALL_JSON, SMALL_JSONL, EDGE_CASES]


def _parse(name: str) -> list[ParsedRecord]:
    fmt = ImportFormat.JSON if name.endswith(".json") else ImportFormat.JSONL
    with open_fixture(name) as stream:
        return list(iter_records(stream, fmt))


def _violations(value: object, key: str | None = None) -> list[str]:
    """What breaks the fixture rules in a payload. Names the rule, never echoes a value."""
    found: list[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            found += _violations(v, k)
    elif isinstance(value, list):
        for item in value:
            found += _violations(item, key)
    elif isinstance(value, str):
        for url in URL.findall(value):
            if urlsplit(url).hostname != "www.example.com":
                found.append("url host is not www.example.com")
        if key in ID_KEYS and not re.fullmatch(r"9[0-9]{15}", value):
            found.append(f"{key} is not 16 digits starting with 9")
        if key in {"pageName", "name"} and not value.startswith("Synthetic"):
            found.append(f"{key} does not start with Synthetic")
    return found


def test_json_and_jsonl_hold_the_same_records() -> None:
    as_json, as_jsonl = _parse(SMALL_JSON), _parse(SMALL_JSONL)
    assert len(as_json) == len(as_jsonl) == 6
    assert [r.payload for r in as_json] == [r.payload for r in as_jsonl]
    assert [canonical_json_sha256(r.payload) for r in as_json] == [
        canonical_json_sha256(r.payload) for r in as_jsonl
    ]
    assert all(r.issue is None for r in as_json + as_jsonl)


def test_the_prepasses_count_the_records() -> None:
    with open_fixture(SMALL_JSON) as stream:
        assert validate_json_array(stream) == 6
    with open_fixture(SMALL_JSONL) as stream:
        assert count_jsonl_records(stream) == 6
    with open_fixture(EDGE_CASES) as stream:
        assert count_jsonl_records(stream) == 11  # the blank line is not a record


def test_edge_case_file_parser_rejections_and_line_numbers() -> None:
    records = _parse(EDGE_CASES)
    assert len(records) == 11
    rejected = {r.index: r.issue.code for r in records if r.issue is not None}
    assert rejected == {
        6: IssueCode.UNSUPPORTED_NULL_CHARACTER,
        7: IssueCode.INVALID_UNICODE,
        8: IssueCode.NOT_AN_OBJECT,
        9: IssueCode.INVALID_JSON,
    }
    assert all(r.payload is None for r in records if r.issue is not None)
    assert [r.line_number for r in records[8:]] == [9, 10, 12]  # the blank line 11 is skipped


def test_the_small_file_keeps_its_unicode() -> None:
    first = _parse(SMALL_JSONL)[0].payload
    assert first is not None and first["text"] == MIXED_TEXT
    assert "‍" in MIXED_TEXT and "‌" in MIXED_TEXT  # ZWJ and ZWNJ


@pytest.mark.parametrize("name", ALL)
def test_fixtures_follow_the_synthetic_data_rules(name: str) -> None:
    payloads = [r.payload for r in _parse(name) if r.payload is not None]
    assert payloads
    assert [v for p in payloads for v in _violations(p)] == []
    texts = [t for p in payloads if isinstance(t := p.get("text"), str)]
    assert all(MARKER in text for text in texts)


@pytest.mark.parametrize("name", ALL)
def test_fixtures_contain_no_raw_nul(name: str) -> None:
    assert b"\x00" not in (FIXTURES / name).read_bytes()


def test_edge_case_escapes_are_written_as_text() -> None:
    data = (FIXTURES / EDGE_CASES).read_bytes()
    assert data.count(b"\\u0000") == 1 and data.count(b"\\ud800") == 1


def test_the_guard_catches_real_looking_values() -> None:
    assert _violations({"url": "https://real.example.org/x"})
    assert _violations({"postId": "1234567890123456"})
    assert _violations({"user": {"id": "8000000000000001"}})
    assert _violations({"pageName": "Some Real Page"})
    assert _violations({"media": [{"id": "9100010000000000", "uri": "http://evil.test/a.jpg"}]})
    assert _violations({"postId": "9000000000000101", "url": "https://www.example.com/a"}) == []
