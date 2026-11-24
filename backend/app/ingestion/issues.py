"""Stable issue codes for import validation reports (M2 plan step 3).

Record issues are stored in ``raw_records.issues`` and shown in the report. They name a code, a
severity and at most a field path: never the record's values (AGENTS.md rule 6). Changing a code
breaks stored reports, so codes are only ever added.
"""

from dataclasses import dataclass
from enum import StrEnum


class Severity(StrEnum):
    ERROR = "error"  # the record is rejected
    WARNING = "warning"  # the record is kept; the report notes the problem


class IssueCode(StrEnum):
    # Parser: the record could not be read or stored.
    INVALID_JSON = "invalid_json"
    INVALID_UTF8 = "invalid_utf8"
    RECORD_TOO_LARGE = "record_too_large"
    NOT_AN_OBJECT = "not_an_object"
    UNSUPPORTED_NULL_CHARACTER = "unsupported_null_character"
    INVALID_UNICODE = "invalid_unicode"
    NESTING_TOO_DEEP = "nesting_too_deep"
    # Adapter: the record's content does not fit the source mapping.
    MISSING_FIELD = "missing_field"
    INVALID_TYPE = "invalid_type"
    BLANK_VALUE = "blank_value"
    VALUE_TOO_LONG = "value_too_long"
    INVALID_TIMESTAMP = "invalid_timestamp"
    NAIVE_TIMESTAMP = "naive_timestamp"
    MISSING_TIMESTAMP = "missing_timestamp"
    TIMESTAMP_MISMATCH = "timestamp_mismatch"
    INVALID_URL = "invalid_url"
    MISSING_AUTHOR = "missing_author"
    UNSUPPORTED_MEDIA_TYPE = "unsupported_media_type"
    DUPLICATE_MEDIA_ID = "duplicate_media_id"


@dataclass(frozen=True)
class Issue:
    code: IssueCode
    severity: Severity
    field: str | None = None

    def to_json(self) -> dict[str, str | None]:
        return {"code": self.code.value, "field": self.field, "severity": self.severity.value}


class FileErrorCode(StrEnum):
    """Whole-file failures: the import job fails and no record is imported."""

    INVALID_ENCODING = "INVALID_ENCODING"
    INVALID_JSON = "INVALID_JSON"
    NOT_A_JSON_ARRAY = "NOT_A_JSON_ARRAY"
    TOO_MANY_RECORDS = "TOO_MANY_RECORDS"
    FILE_INTEGRITY_ERROR = "FILE_INTEGRITY_ERROR"
    ADAPTER_UNAVAILABLE = "ADAPTER_UNAVAILABLE"
    ADAPTER_MISMATCH = "ADAPTER_MISMATCH"


class ImportFileError(Exception):
    """The file as a whole can't be imported. ``str()`` is the code only: safe to log."""

    def __init__(self, code: FileErrorCode) -> None:
        super().__init__(code.value)
        self.code = code
