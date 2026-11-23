"""Liveness and readiness checks (§14.2). Never return config, credentials or paths here."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from redis import Redis
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import get_redis
from app.db.session import get_db
from app.processing.health import HealthStatus, check_worker_health

router = APIRouter(tags=["health"])


@router.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
def ready(
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> dict[str, object]:
    checks: dict[str, str] = {}

    try:
        db.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "unavailable"

    try:
        redis.ping()
        checks["queue"] = "ok"
    except Exception:
        checks["queue"] = "unavailable"

    healthy = all(v == "ok" for v in checks.values())
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "ok" if healthy else "degraded", "checks": checks}


@router.get("/health/worker")
def worker(response: Response, redis: Annotated[Redis, Depends(get_redis)]) -> dict[str, object]:
    """Can the job system run jobs? Passive: never blocks on a job (plan 0004)."""
    health = check_worker_health(redis)
    # A GET with a side effect (may enqueue a canary): caches must not hide state.
    response.headers["Cache-Control"] = "no-store"
    if health.status is HealthStatus.DEGRADED:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": health.status, "checks": {"workers": health.workers, "jobs": health.jobs}}
