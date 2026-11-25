"""Create a data source (dev services, M2-04e; rules in docs/plans/M2-04e-dev-services.md).

The platform comes from the adapter, never from the caller. No update or delete exists, so the
immutability of platform and adapter (ADR 0006 §5) holds by absence. No actor yet: not safe to
expose before M4.
"""

from sqlalchemy.orm import Session

from app.ingestion.adapters import UnknownAdapterError, get_adapter
from app.models import DataSource
from app.repositories import data_sources, projects
from app.services.errors import clean_text, conflict, invalid, not_found
from app.services.projects import is_valid_slug


def create_data_source(
    session: Session,
    *,
    project_slug: str,
    name: str,
    adapter: str,
    description: str = "",
) -> DataSource:
    """Insert a data source; never commits. Raises ``AppError`` for bad input or a duplicate."""
    clean_text(project_slug, "project", max_len=63)
    project = projects.get_by_slug(session, project_slug) if is_valid_slug(project_slug) else None
    if project is None:
        raise not_found("project")
    clean_text(name, "name", max_len=200)
    clean_text(adapter, "adapter", max_len=64)
    try:
        source_platform = get_adapter(adapter).source_platform
    except UnknownAdapterError:
        raise invalid("adapter", "is not a registered adapter") from None
    clean_text(description, "description", max_len=None, blank=True)

    source = DataSource(
        project_id=project.id,
        name=name,
        description=description,
        source_platform=source_platform,
        adapter=adapter,
    )
    if not data_sources.add(session, source):
        raise conflict("data source")
    return source
