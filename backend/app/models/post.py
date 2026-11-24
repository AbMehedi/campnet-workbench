"""Posts: the normalized form of an accepted raw record (design §5.1; plan M2 §4 step 4b).

A post is written once, by the import service, from the accepted raw record that created it. The
append-only trigger (ADR 0006 §2) rejects UPDATE and DELETE, so a post and its link to the
evidence never change; corrections will be new revisions or events (rule 4), not edits.

The original text is stored exactly as received (``NULL`` = the record had no text, ``''`` = an
empty text). Offsets for annotations refer to text revisions (M3-04), not to this column.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import created_at_column, not_blank, uuid_pk
from app.models.source import PLATFORM_PATTERN


class Post(Base):
    __tablename__ = "posts"
    __table_args__ = (
        CheckConstraint(f"source_platform ~ '{PLATFORM_PATTERN}'", name="platform_format"),
        CheckConstraint(not_blank("source_record_id"), name="source_record_id_not_blank"),
        CheckConstraint(not_blank("language_tag"), name="language_tag_not_blank"),
        CheckConstraint(
            f"author_ref IS NULL OR {not_blank('author_ref')}", name="author_ref_not_blank"
        ),
        CheckConstraint("jsonb_typeof(source_metadata) = 'object'", name="source_metadata_object"),
        # The D4 identity key (ADR 0006 §4): one post per source post per project.
        UniqueConstraint(
            "project_id", "source_platform", "source_record_id", name="uq_posts_source_identity"
        ),
        UniqueConstraint("raw_record_id", name="uq_posts_raw_record_id"),
        # Target of composite FKs from project-scoped children (post_media, step 11).
        UniqueConstraint("id", "project_id", name="uq_posts_id_project"),
        # The raw record must be in the post's project and carry the post's source_record_id,
        # so the database pins a post's identity to the evidence it came from.
        ForeignKeyConstraint(
            ["raw_record_id", "project_id", "source_record_id"],
            ["raw_records.id", "raw_records.project_id", "raw_records.source_record_id"],
            name="fk_posts_raw_record_identity",
            ondelete="RESTRICT",
        ),
        # The data source must be in the post's project and have the post's platform.
        ForeignKeyConstraint(
            ["data_source_id", "project_id", "source_platform"],
            ["data_sources.id", "data_sources.project_id", "data_sources.source_platform"],
            name="fk_posts_data_source_project_platform",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False
    )
    # The source that first imported the post; later duplicates stay on their raw records.
    data_source_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    raw_record_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    # Identifiers compare byte-wise: COLLATE "C" (ADR 0005).
    source_platform: Mapped[str] = mapped_column(String(32, collation="C"), nullable=False)
    source_record_id: Mapped[str] = mapped_column(String(256, collation="C"), nullable=False)
    # Reference only; never fetched (ADR 0006).
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    text_original: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Copied from the import batch.
    language_tag: Mapped[str] = mapped_column(String(35), nullable=False)
    author_ref: Mapped[str | None] = mapped_column(String(256, collation="C"), nullable=True)
    # NOT NULL jsonb object: no none_as_null, so Python None is stored as JSON null and the CHECK
    # rejects it instead of it being read as "absent".
    source_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = created_at_column()
