"""Upload pieces without services (plan M2-05b1a): filenames, header checks, envelopes, no echo.

Requests here are refused before any database or Redis call (middleware, or validation before
the route runs), so ``create_app`` with test settings needs neither.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.errors import AppError, ErrorCode, code_for_status
from app.core.upload_limit import MULTIPART_OVERHEAD_BYTES, check_upload_headers
from app.main import create_app
from app.services.import_uploads import sanitize_filename
from app.services.projects import check_language_tag
from tests.support.settings import secure_settings

LIMIT = 1000
MP = b"multipart/form-data; boundary=abc"
UPLOAD = f"/api/v1/projects/{uuid.uuid4()}/imports"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (None, ""),
        ("", ""),
        ("export.jsonl", "export.jsonl"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\export.json", "export.json"),
        ("a\x00b\x1fc\x7fd.json", "abcd.json"),
        ("evil\u202egpj.jsonl", "evilgpj.jsonl"),  # right-to-left override removed
        ("\u2066x\u2069\u200e\u061c.json", "x.json"),
        ("ক্\u200dষ ক্\u200cষ.jsonl", "ক্\u200dষ ক্\u200cষ.jsonl"),  # ZWJ/ZWNJ kept
        ("ভাষা-২০২৬.json", "ভাষা-২০২৬.json"),
        ("dir/", ""),
        ("a\u2028b\u2029c.json", "abc.json"),  # line/paragraph separators
        ("ok\U000e0041\U000e0042.json", "ok.json"),  # tag characters
        ("..", ".."),  # display text only: never a path
        (".", "."),
    ],
)
def test_sanitize_filename(name: str | None, expected: str) -> None:
    assert sanitize_filename(name) == expected


def test_sanitize_filename_caps_code_points() -> None:
    assert sanitize_filename("ক" * 300) == "ক" * 255


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([(b"content-type", MP), (b"content-length", b"10")], None),
        (
            [(b"Content-Type", b'Multipart/Form-Data; Boundary="x"'), (b"content-length", b"1")],
            None,
        ),
        ([(b"content-type", b"application/json"), (b"content-length", b"2")], 415),
        ([(b"content-type", b"application/x-www-form-urlencoded"), (b"content-length", b"2")], 415),
        ([(b"content-type", b"multipart/form-data"), (b"content-length", b"2")], 415),
        ([(b"content-type", b"multipart/form-data; boundary="), (b"content-length", b"2")], 415),
        ([(b"content-length", b"2")], 415),
        ([(b"content-type", MP), (b"content-type", MP), (b"content-length", b"2")], 415),
        ([(b"content-type", MP)], 411),
        (
            [(b"content-type", MP), (b"transfer-encoding", b"chunked"), (b"content-length", b"5")],
            411,
        ),
        (
            [(b"content-type", MP), (b"Transfer-Encoding", b"identity"), (b"content-length", b"5")],
            411,
        ),
        ([(b"content-type", MP), (b"content-length", b"1"), (b"content-length", b"1")], 411),
        ([(b"content-type", MP), (b"content-length", b"-1")], 411),
        ([(b"content-type", MP), (b"content-length", b"1e3")], 411),
        ([(b"content-type", MP), (b"content-length", "১".encode())], 411),
        (
            [
                (b"content-type", MP),
                (b"content-length", str(LIMIT + MULTIPART_OVERHEAD_BYTES).encode()),
            ],
            None,
        ),
        (
            [
                (b"content-type", MP),
                (b"content-length", str(LIMIT + MULTIPART_OVERHEAD_BYTES + 1).encode()),
            ],
            413,
        ),
    ],
)
def test_check_upload_headers(headers: list[tuple[bytes, bytes]], expected: int | None) -> None:
    refusal = check_upload_headers(headers, LIMIT)
    assert (refusal[0] if refusal else None) == expected


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (411, ErrorCode.LENGTH_REQUIRED),
        (413, ErrorCode.PAYLOAD_TOO_LARGE),
        (415, ErrorCode.UNSUPPORTED_MEDIA_TYPE),
        (503, ErrorCode.SERVICE_UNAVAILABLE),
    ],
)
def test_new_status_codes(status: int, code: ErrorCode) -> None:
    assert code_for_status(status) is code


@pytest.mark.parametrize("tag", ["bn", "bn-BD", "en-Latn-US"])
def test_language_tag_accepted(tag: str) -> None:
    assert check_language_tag(tag, "language_tag") == tag


@pytest.mark.parametrize("tag", ["বাংলা", "bn-১", "bn\n", "b", "bn-", "x" * 36])
def test_language_tag_refused(tag: str) -> None:
    with pytest.raises(AppError) as caught:
        check_language_tag(tag, "language_tag")
    (detail,) = caught.value.details
    assert detail["field"] == "language_tag"
    # Fixed reasons only (the example "bn" in the reason is part of the fixed text).
    assert detail["reason"] in {
        "must look like a BCP 47 tag, for example bn or bn-BD",
        "is longer than 35 characters",
    }


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(secure_settings(app_env="test", max_upload_bytes=LIMIT))) as c:
        yield c


def _assert_envelope(resp: Any, status: int, code: str) -> None:
    assert resp.status_code == status
    body = resp.json()["error"]
    assert body["code"] == code
    # Refused inside RequestContextMiddleware: the same request id in header and body.
    assert body["request_id"] and body["request_id"] == resp.headers["x-request-id"]


def test_wrong_media_type_is_415_with_request_id(client: TestClient) -> None:
    resp = client.post(UPLOAD, json={"file": "x"})
    _assert_envelope(resp, 415, "UNSUPPORTED_MEDIA_TYPE")
    resp = client.post(UPLOAD, data={"format": "jsonl"})  # urlencoded
    _assert_envelope(resp, 415, "UNSUPPORTED_MEDIA_TYPE")


def test_missing_length_is_411(client: TestClient) -> None:
    def body() -> Iterator[bytes]:
        yield b"--abc--\r\n"

    resp = client.post(UPLOAD, content=body(), headers={"content-type": MP.decode()})
    assert "content-length" not in {k.lower() for k in resp.request.headers}
    _assert_envelope(resp, 411, "LENGTH_REQUIRED")


def test_oversize_by_header_is_413(client: TestClient) -> None:
    big = b"x" * (LIMIT + MULTIPART_OVERHEAD_BYTES + 1)
    resp = client.post(UPLOAD, files={"file": ("a.jsonl", big)}, data={"format": "jsonl"})
    _assert_envelope(resp, 413, "PAYLOAD_TOO_LARGE")


def test_other_routes_are_not_limited(client: TestClient) -> None:
    assert client.get("/api/v1/health/live").status_code == 200


MARKER = "স১-marker"


def test_malformed_uuids_are_not_echoed(client: TestClient) -> None:
    resp = client.post(
        f"/api/v1/projects/{MARKER}/imports",
        files={"file": ("a.jsonl", b"{}\n")},
        data={"format": "jsonl", "data_source_id": MARKER + "x"},
    )
    assert resp.status_code == 422
    details = resp.json()["error"]["details"]
    assert {d["field"] for d in details} == {"project_id", "data_source_id"}
    assert all(d["reason"] == "must be a UUID" for d in details)
    assert "স" not in resp.text and "১" not in resp.text and "marker" not in resp.text


def test_bad_enum_values_are_not_echoed(client: TestClient) -> None:
    resp = client.post(
        UPLOAD,
        files={"file": ("a.jsonl", b"{}\n")},
        data={
            "format": "xml-" + MARKER,
            "data_source_id": str(uuid.uuid4()),
            "duplicate_policy": "overwrite-" + MARKER,
        },
    )
    assert resp.status_code == 422
    assert {d["field"] for d in resp.json()["error"]["details"]} == {"format", "duplicate_policy"}
    assert "marker" not in resp.text and "overwrite" not in resp.text


def test_missing_file_part_is_422(client: TestClient) -> None:
    resp = client.post(
        UPLOAD,
        files={"other": ("a.txt", b"x")},
        data={"format": "jsonl", "data_source_id": str(uuid.uuid4())},
    )
    assert resp.status_code == 422
    assert [d["field"] for d in resp.json()["error"]["details"]] == ["file"]


def test_production_has_no_upload_route() -> None:
    with TestClient(create_app(secure_settings())) as prod:
        resp = prod.post(UPLOAD, files={"file": ("a.jsonl", b"{}\n")}, data={"format": "jsonl"})
        assert resp.status_code == 404  # neither the route nor the middleware exists
        assert UPLOAD not in prod.get("/api/v1/health/live").text
