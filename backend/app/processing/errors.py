"""Exceptions of processing jobs (plan M2-05a2). Their messages are codes only: safe to log."""


class JobLostError(Exception):
    """A fenced transition matched nothing: another attempt (or a sweep) owns the job now.

    Raised inside a chunk or finalize transaction, it rolls that transaction back.
    """

    def __init__(self) -> None:
        super().__init__("job lost")


class JobFailedError(Exception):
    """What a failed job raises to RQ, in place of the original exception (plan D6).

    RQ stores the traceback and ``str()`` of the raised exception in Redis; this one carries the
    error code only, and is raised ``from None`` so the original is not stored with it.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
