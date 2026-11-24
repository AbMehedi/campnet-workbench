"""Data sources: how a project's records were collected (design §5.1; plan M2 §4 step 2).

A data source names the platform and the ingestion adapter (e.g. ``apify.facebook_posts``) used
for its imports. Whether the adapter exists is checked by the service, not the database.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import created_at_column, not_blank, updated_at_column, uuid_pk

PLATFORM_PATTERN = "^[a-z0-9_]+$"
ADAPTER_PATTERN = r"^[a-z0-9_]+(\.[a-z0-9_]+)*$"


class DataSource(Base):
    __tablename__ = "data_sources"
    __table_args__ = (
        CheckConstraint(not_blank("name"), name="name_not_blank"),
        CheckConstraint(f"source_platform ~ '{PLATFORM_PATTERN}'", name="platform_format"),
        CheckConstraint(f"adapter ~ '{ADAPTER_PATTERN}'", name="adapter_format"),
        UniqueConstraint("project_id", "name", name="uq_data_sources_project_name"),
        # Target of composite FKs that keep child rows in the data source's own project.
        UniqueConstraint("id", "project_id", name="uq_data_sources_id_project"),
        # Target of the posts FK that pins a post's platform to its data source's (ADR 0006 §5).
        UniqueConstraint(
            "id", "project_id", "source_platform", name="uq_data_sources_id_project_platform"
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    # Identifiers compare byte-wise: COLLATE "C" (ADR 0005).
    source_platform: Mapped[str] = mapped_column(String(32, collation="C"), nullable=False)
    adapter: Mapped[str] = mapped_column(String(64, collation="C"), nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
