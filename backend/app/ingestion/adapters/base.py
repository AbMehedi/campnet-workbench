"""Types shared by source adapters (M2 plan §4 step 4a).

An adapter maps one parsed source record to a ``NormalizedRecord``: the post fields, the media
references and the issues found. Adapters are pure: no database, no clock, no I/O.

Rule 6: post content never appears in a repr or an exception message. Content fields are
declared with ``repr=False`` and invariant errors use fixed messages.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Protocol

from app.ingestion.issues import Issue, Severity

MAX_SOURCE_ID_LENGTH = 256  # raw_records.source_record_id / posts.source_record_id: varchar(256)
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class MediaRef:
    """A media item referenced by a record, at its position in the source ``media`` array."""

    position: int
    source_media_id: str | None
    source_url: str | None = field(repr=False)
    media_type: Literal["image"]
    declared_width: int | None
    declared_height: int | None
    source_metadata: dict[str, object] = field(repr=False)


@dataclass(frozen=True, slots=True)
class NormalizedPost:
    """Post fields taken from the record. Project, batch and language come from the import."""

    source_url: str | None = field(repr=False)
    published_at: datetime | None  # tz-aware UTC
    text_original: str | None = field(repr=False)
    author_ref: str | None = field(repr=False)
    source_metadata: dict[str, object] = field(repr=False)


@dataclass(frozen=True, slots=True)
class NormalizedRecord:
    """The outcome of normalizing one record.

    The invariants mirror the ``raw_records`` CHECKs (``kept_has_identity``,
    ``rejected_has_no_content``), so a record that passes them can always be stored.
    """

    source_record_id: str | None
    post: NormalizedPost | None
    media: tuple[MediaRef, ...]
    issues: tuple[Issue, ...]
    content_sha256: str | None

    def __post_init__(self) -> None:
        has_error = any(issue.severity is Severity.ERROR for issue in self.issues)
        if (self.post is None) != has_error:
            raise ValueError("a record has a post exactly when it has no error issue")
        if (self.content_sha256 is None) != (self.post is None):
            raise ValueError("a record has a content hash exactly when it has a post")
        if self.post is None and self.media:
            raise ValueError("a rejected record has no media references")
        if self.post is not None and self.source_record_id is None:
            raise ValueError("an accepted record has a source record ID")
        if self.content_sha256 is not None and not _SHA256.fullmatch(self.content_sha256):
            raise ValueError("the content hash is 64 lowercase hex characters")
        if self.source_record_id is not None and (
            not self.source_record_id.strip() or len(self.source_record_id) > MAX_SOURCE_ID_LENGTH
        ):
            raise ValueError("the source record ID is not blank and at most 256 characters")
        if self.post is not None and self.post.published_at is not None:
            if self.post.published_at.utcoffset() != timedelta(0):
                raise ValueError("published_at is timezone-aware UTC")


class SourceAdapter(Protocol):
    """Maps records of one source format to normalized posts. Versioned: v1 never changes."""

    @property
    def adapter_id(self) -> str: ...

    @property
    def version(self) -> int: ...

    @property
    def source_platform(self) -> str: ...

    def normalize(self, payload: Mapping[str, object]) -> NormalizedRecord: ...


class UnknownAdapterError(KeyError):
    """No adapter is registered under the requested ID and version."""
