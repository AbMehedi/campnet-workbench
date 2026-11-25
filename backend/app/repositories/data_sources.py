"""Inserts for ``data_sources``."""

from sqlalchemy.orm import Session

from app.models import DataSource
from app.repositories._unique import add_if_unique


def add(session: Session, source: DataSource) -> bool:
    """False when the project already has a data source with this name."""
    return add_if_unique(session, source, "uq_data_sources_project_name")
