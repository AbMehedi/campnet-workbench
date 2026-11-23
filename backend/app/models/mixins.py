"""Shared column helpers for ORM models."""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column


def uuid_pk() -> Mapped[uuid.UUID]:
    """UUIDv7 primary key: generated app-side, with a server default for raw-SQL inserts."""
    return mapped_column(
        Uuid, primary_key=True, default=uuid.uuid7, server_default=text("uuidv7()")
    )


def created_at_column() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


def updated_at_column() -> Mapped[datetime]:
    """Bumped by ORM updates only; Core/bulk updates must set it themselves."""
    return mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


def not_blank(column: str) -> str:
    """CHECK expression: at least one non-whitespace character."""
    return f"{column} ~ '[^[:space:]]'"


def one_of(column: str, values: type[StrEnum]) -> str:
    """CHECK expression restricting ``column`` to the enum's values."""
    quoted = ", ".join(f"'{member.value}'" for member in values)
    return f"{column} IN ({quoted})"
