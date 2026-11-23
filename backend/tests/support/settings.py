"""Settings that pass the production guard (ADR 0004), for tests of production behaviour."""

import secrets
from typing import Any

from app.core.config import Settings

SECURE_SECRET_KEY = secrets.token_urlsafe(48)
SECURE_DATABASE_URL = "postgresql+psycopg://campnet:synthetic-test-password@localhost:5432/campnet"


def secure_settings(**overrides: Any) -> Settings:
    """Settings with a generated key and a non-placeholder DB password; ignores ``.env``."""
    values: dict[str, Any] = {
        "app_env": "production",
        "app_secret_key": SECURE_SECRET_KEY,
        "database_url": SECURE_DATABASE_URL,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)
