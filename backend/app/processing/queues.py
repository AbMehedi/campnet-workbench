"""Queue names and the one way to enqueue a job (carries the request ID to the worker)."""

from collections.abc import Callable
from typing import Any

from rq import Queue
from rq.job import Job

from app.core.logging import request_id_var

DEFAULT_QUEUE = "default"
# Served by its own small worker process, so long jobs on `default` can't delay the canary.
HEALTH_QUEUE = "health"
WORKER_QUEUE_CHOICES = (DEFAULT_QUEUE, HEALTH_QUEUE)


def enqueue(
    queue: Queue,
    func: Callable[..., object],
    *,
    args: tuple[object, ...] = (),
    kwargs: dict[str, object] | None = None,
    meta: dict[str, object] | None = None,
    **job_options: Any,
) -> Job:
    """Enqueue ``func`` with the current request ID in job meta.

    The meta is part of the job when it's created, so a worker can never see the job without
    it. ``job_options`` are RQ options (``timeout``, ``ttl``, ``result_ttl``, ...), kept apart
    from the job function's own ``args``/``kwargs``.
    """
    merged = dict(meta or {})
    request_id = request_id_var.get()
    if request_id is not None:
        merged["request_id"] = request_id
    return queue.enqueue_call(func, args=args, kwargs=kwargs, meta=merged, **job_options)
