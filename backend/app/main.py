"""FastAPI application entry point."""

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1 import health, imports
from app.core.config import RELAXED_ENVS, Settings, load_settings_or_exit
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.core.request_context import HEADER as REQUEST_ID_HEADER
from app.core.request_context import RequestContextMiddleware
from app.core.upload_limit import UploadLimitMiddleware
from app.core.version import APP_VERSION


def create_app(settings: Settings | None = None) -> FastAPI:
    # Fail fast on insecure configuration (ADR 0004), also for `uvicorn --factory`.
    settings = settings or load_settings_or_exit()
    include_traceback = settings.app_env == "development"  # ADR 0003
    configure_logging("api", settings.log_level, include_traceback=include_traceback)

    app = FastAPI(
        title="CampNet Data Workbench API",
        version=APP_VERSION,
        # Don't publish the interactive schema in production deployments.
        docs_url=None if settings.app_env == "production" else "/api/docs",
        openapi_url=None if settings.app_env == "production" else "/api/openapi.json",
    )
    app.state.settings = settings  # read via app.api.deps.get_app_settings
    # Unauthenticated ingestion exists only in development and test until M4-02 (ADR 0006 §6).
    ingestion = settings.app_env in RELAXED_ENVS
    if ingestion:
        # Added before RequestContextMiddleware, so it runs inside it: its refusals carry the
        # request id, CORS headers and an access-log line.
        app.add_middleware(UploadLimitMiddleware, max_upload_bytes=settings.max_upload_bytes)
    app.add_middleware(RequestContextMiddleware, include_traceback=include_traceback)
    # CORS is added last = outermost, so even 500s sent by RequestContextMiddleware carry CORS
    # headers and browsers can read the body and X-Request-ID. Preflights skip request IDs.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[REQUEST_ID_HEADER],
    )
    register_exception_handlers(app)
    app.include_router(health.router, prefix="/api/v1")
    if ingestion:
        app.include_router(imports.router, prefix="/api/v1")
        logging.getLogger(__name__).warning(
            "unauthenticated ingestion routes enabled (development/test only)"
        )
    return app


app = create_app()
