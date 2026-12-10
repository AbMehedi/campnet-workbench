"""Expected failures of the dev services, as ``AppError`` (the API envelope already handles it).

Messages are the fixed text of each code; ``details`` name a field and a fixed reason, never
what the caller typed (AGENTS.md rule 6).
"""

from http import HTTPStatus

from app.core.errors import MESSAGES, AppError, ErrorCode


def invalid(field: str, reason: str) -> AppError:
    return AppError(
        ErrorCode.VALIDATION_ERROR,
        MESSAGES[ErrorCode.VALIDATION_ERROR],
        status_code=HTTPStatus.UNPROCESSABLE_CONTENT,
        details=[{"location": None, "field": field, "reason": reason}],
    )


def not_found(what: str) -> AppError:
    return AppError(
        ErrorCode.NOT_FOUND,
        MESSAGES[ErrorCode.NOT_FOUND],
        status_code=HTTPStatus.NOT_FOUND,
        details=[{"location": None, "field": what, "reason": "not found"}],
    )


def conflict(what: str, reason: str = "already exists") -> AppError:
    return AppError(
        ErrorCode.CONFLICT,
        MESSAGES[ErrorCode.CONFLICT],
        status_code=HTTPStatus.CONFLICT,
        details=[{"location": None, "field": what, "reason": reason}],
    )


def too_large(what: str) -> AppError:
    return AppError(
        ErrorCode.PAYLOAD_TOO_LARGE,
        MESSAGES[ErrorCode.PAYLOAD_TOO_LARGE],
        status_code=HTTPStatus.CONTENT_TOO_LARGE,
        details=[{"location": None, "field": what, "reason": "too large"}],
    )


def unavailable() -> AppError:
    return AppError(
        ErrorCode.SERVICE_UNAVAILABLE,
        MESSAGES[ErrorCode.SERVICE_UNAVAILABLE],
        status_code=HTTPStatus.SERVICE_UNAVAILABLE,
    )


def clean_text(value: object, field: str, *, max_len: int | None, blank: bool = False) -> str:
    """A text input that is safe to hand to PostgreSQL, or ``invalid(field, ...)``.

    No NUL (psycopg raises ``DataError``), no lone surrogate (Python makes them from invalid
    UTF-8 in ``argv``, and they can't be encoded), a length limit in code points, and not blank
    unless allowed. ``str.strip`` is the stricter blank test (NBSP, U+0085, the ideographic
    space), so nothing passes that the database's own CHECK refuses.
    """
    if not isinstance(value, str):
        raise invalid(field, "must be text")
    if "\x00" in value or any("\ud800" <= ch <= "\udfff" for ch in value):
        raise invalid(field, "contains a character that cannot be stored")
    if max_len is not None and len(value) > max_len:
        raise invalid(field, f"is longer than {max_len} characters")
    if not blank and not value.strip():
        raise invalid(field, "must not be blank")
    return value
