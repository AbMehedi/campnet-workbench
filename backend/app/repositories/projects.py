"""Queries and inserts for ``projects``."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Project
from app.repositories._unique import add_if_unique


def get_by_slug(session: Session, slug: str) -> Project | None:
    return session.scalars(select(Project).where(Project.slug == slug)).first()


def add(session: Session, project: Project) -> bool:
    """False when the slug is taken."""
    return add_if_unique(session, project, "uq_projects_slug")
