"""Users: identity and account status (design §5.1). Auth columns arrive with M4-01."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.mixins import created_at_column, not_blank, one_of, updated_at_column, uuid_pk

if TYPE_CHECKING:
    from app.models.project import ProjectMembership


class UserStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("email !~ '[[:space:]]'", name="email_no_whitespace"),
        CheckConstraint("position('@' in email) > 1", name="email_has_at"),
        CheckConstraint(not_blank("display_name"), name="display_name_not_blank"),
        CheckConstraint(one_of("status", UserStatus), name="status"),
        # Case-insensitive uniqueness is enforced by the database, not by app-side normalization.
        Index("uq_users_email_lower", text("lower(email)"), unique=True),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=UserStatus.ACTIVE, server_default=UserStatus.ACTIVE
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    memberships: Mapped[list[ProjectMembership]] = relationship(
        back_populates="user", lazy="raise", passive_deletes="all"
    )
