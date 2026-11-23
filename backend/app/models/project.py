"""Projects and project-scoped role memberships (design §5.1, §5.3, §11.2).

Memberships are one row per (project, user, role) with no implied hierarchy: project ``admin``
does not grant annotation rights. Revoking sets ``revoked_at``; rows are never deleted.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.mixins import created_at_column, not_blank, one_of, updated_at_column, uuid_pk
from app.models.user import User


class ProjectStatus(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class ProjectRole(StrEnum):
    ADMIN = "admin"
    CURATOR = "curator"
    ANNOTATOR = "annotator"
    REVIEWER = "reviewer"
    ADJUDICATOR = "adjudicator"


# Lowercase ASCII words joined by single hyphens. Slugs are immutable once created (plan 0003).
SLUG_PATTERN = "^[a-z0-9]+(-[a-z0-9]+)*$"
DEFAULT_TIMEZONE = "Asia/Dhaka"


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint(f"slug ~ '{SLUG_PATTERN}'", name="slug_format"),
        CheckConstraint(not_blank("name"), name="name_not_blank"),
        CheckConstraint(not_blank("default_language"), name="default_language_not_blank"),
        CheckConstraint(one_of("status", ProjectStatus), name="status"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    slug: Mapped[str] = mapped_column(String(63), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    # BCP 47 tag. No default: the caller chooses (config-driven language packs).
    default_language: Mapped[str] = mapped_column(String(35), nullable=False)
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_TIMEZONE, server_default=DEFAULT_TIMEZONE
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ProjectStatus.ACTIVE,
        server_default=ProjectStatus.ACTIVE,
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    memberships: Mapped[list[ProjectMembership]] = relationship(
        back_populates="project", lazy="raise", passive_deletes="all"
    )


class ProjectMembership(Base):
    __tablename__ = "project_memberships"
    __table_args__ = (
        CheckConstraint(one_of("role", ProjectRole), name="role"),
        CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at", name="revoked_after_created"
        ),
        # At most one active grant per (project, user, role); revoked rows are kept as history.
        Index(
            "uq_project_memberships_active_role",
            "project_id",
            "user_id",
            "role",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    project: Mapped[Project] = relationship(back_populates="memberships", lazy="raise")
    user: Mapped[User] = relationship(back_populates="memberships", lazy="raise")
