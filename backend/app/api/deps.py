"""Shared FastAPI dependencies."""

from typing import Annotated

from fastapi import Depends, Request
from redis import Redis
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.redis import request_redis_client
from app.db.session import get_sessionmaker
from app.storage import ObjectStorage, get_storage


def get_app_settings(request: Request) -> Settings:
    """Settings the running app was built with (see ``create_app``)."""
    settings: Settings = request.app.state.settings
    return settings


def get_redis(settings: Annotated[Settings, Depends(get_app_settings)]) -> Redis:
    """Redis client for the app's configured URL (request-path use only)."""
    return request_redis_client(settings.redis_url)


def get_session_factory() -> sessionmaker[Session]:
    """For services that own their transactions (uploads): they commit before the job runs."""
    return get_sessionmaker()


def get_storage_dep() -> ObjectStorage:
    return get_storage()
