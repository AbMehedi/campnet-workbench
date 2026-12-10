"""Refuse an import upload by its headers, before the body is read (plan M2-05b1a).

FastAPI parses a multipart body before any dependency runs, so the limits must sit in front of
the app. FastAPI's own ``max_body_size`` answers in plain text; this answers with the standard
error envelope. Added to the app *before* ``RequestContextMiddleware``, so it runs inside it and
its responses carry the request id, CORS headers and an access-log line.
"""

import re
from http import HTTPStatus

from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.errors import ErrorCode, error_response

UPLOAD_PATH = re.compile(r"/api/v1/projects/[^/]+/imports")
MULTIPART_OVERHEAD_BYTES = 1 << 20  # boundaries, part headers and the small form fields
_DIGITS = re.compile(r"[0-9]{1,20}")


def check_upload_headers(
    headers: list[tuple[bytes, bytes]], max_upload_bytes: int
) -> tuple[int, ErrorCode] | None:
    """The refusal for these request headers, or None when the body may be read."""
    content_types = [v for k, v in headers if k.lower() == b"content-type"]
    if len(content_types) != 1 or not _is_multipart_with_boundary(content_types[0]):
        return HTTPStatus.UNSUPPORTED_MEDIA_TYPE, ErrorCode.UNSUPPORTED_MEDIA_TYPE
    # A Transfer-Encoding (chunked) body is framed by its chunks, not by Content-Length: its
    # real size is unknown until read, so it has no usable length.
    if any(k.lower() == b"transfer-encoding" for k, _ in headers):
        return HTTPStatus.LENGTH_REQUIRED, ErrorCode.LENGTH_REQUIRED
    lengths = [v for k, v in headers if k.lower() == b"content-length"]
    if len(lengths) != 1:
        return HTTPStatus.LENGTH_REQUIRED, ErrorCode.LENGTH_REQUIRED
    value = lengths[0].decode("latin-1").strip()
    if _DIGITS.fullmatch(value) is None:
        return HTTPStatus.LENGTH_REQUIRED, ErrorCode.LENGTH_REQUIRED
    if int(value) > max_upload_bytes + MULTIPART_OVERHEAD_BYTES:
        return HTTPStatus.CONTENT_TOO_LARGE, ErrorCode.PAYLOAD_TOO_LARGE
    return None


def _is_multipart_with_boundary(raw: bytes) -> bool:
    main, *params = raw.decode("latin-1").split(";")
    if main.strip().lower() != "multipart/form-data":
        return False
    for param in params:
        name, _, value = param.partition("=")
        if name.strip().lower() == "boundary" and value.strip().strip('"'):
            return True
    return False


class UploadLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_upload_bytes: int) -> None:
        self.app = app
        self.max_upload_bytes = max_upload_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and UPLOAD_PATH.fullmatch(scope["path"])
        ):
            refusal = check_upload_headers(scope["headers"], self.max_upload_bytes)
            if refusal is not None:
                status, code = refusal
                await error_response(status, code)(scope, receive, send)
                return
        await self.app(scope, receive, send)
