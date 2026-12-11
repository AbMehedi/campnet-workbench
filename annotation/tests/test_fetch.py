from __future__ import annotations

import httpx
import pytest
from conftest import GLOBAL_IP, cdn_url, jpeg_bytes, png_bytes

from campnet_annotation import fetch
from campnet_annotation.fetch import FetchError, check_url, fetch_image, oe_expiry, pick_address


def _client(handler: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(transport=handler, follow_redirects=False, trust_env=False)


def _code(call: object) -> str:
    with pytest.raises(FetchError) as caught:
        call()  # type: ignore[operator]
    return caught.value.code


@pytest.mark.parametrize(
    "url",
    [
        "https://fbcdn.net/a.jpg",
        "https://scontent.x-1.fbcdn.net/a.jpg?oe=1",
        "https://A.FBCDN.NET:443/b",
    ],
)
def test_allowed_urls(url: str) -> None:
    check_url(url)


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("http://scontent.fbcdn.net/a.jpg", "scheme_not_allowed"),
        ("https://evilfbcdn.net/a.jpg", "host_not_allowed"),
        ("https://fbcdn.net.evil.example/a.jpg", "host_not_allowed"),
        ("https://127.0.0.1/a.jpg", "host_not_allowed"),
        ("https://scontent.fbcdn.net:8443/a.jpg", "port_not_allowed"),
        ("https://user:pw@scontent.fbcdn.net/a.jpg", "userinfo_not_allowed"),
    ],
)
def test_refused_urls(url: str, code: str) -> None:
    assert _code(lambda: check_url(url)) == code


def test_oe_expiry_reads_hex_seconds() -> None:
    assert oe_expiry(cdn_url("a", oe=0x6790F2A1)) == 0x6790F2A1
    assert oe_expiry(cdn_url("a")) is None
    assert oe_expiry("https://x.fbcdn.net/a?oe=zz") is None
    assert oe_expiry("https://x.fbcdn.net/a?oe=1&oe=2") is None


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "192.168.1.5",
        "169.254.1.1",
        "100.64.0.1",
        "0.0.0.0",  # noqa: S104 - an address that must be refused, not a bind
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:10.0.0.1",
        "192.0.2.1",
    ],
)
def test_non_global_addresses_are_refused(address: str) -> None:
    assert _code(lambda: pick_address([GLOBAL_IP, address])) == "address_not_allowed"


def test_global_address_is_used() -> None:
    assert pick_address([GLOBAL_IP]) == GLOBAL_IP
    assert _code(lambda: pick_address([])) == "dns_no_address"


def test_connects_to_checked_address_with_original_host_and_no_cookies() -> None:
    seen: list[httpx.Request] = []
    image = png_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=image, headers={"Set-Cookie": "c=1; Path=/"})

    url = cdn_url("a", oe=0x7FFFFFFF)
    with _client(httpx.MockTransport(handler)) as client:
        first = fetch_image(client, url, lambda host: [GLOBAL_IP])
        fetch_image(client, url, lambda host: [GLOBAL_IP])

    assert (first.format, first.width, first.height, first.data) == ("png", 4, 3, image)
    request = seen[0]
    assert request.url.host == GLOBAL_IP
    assert request.headers["Host"] == "scontent.synthetic-1.fbcdn.net"
    assert request.extensions["sni_hostname"] == "scontent.synthetic-1.fbcdn.net"
    assert request.url.query == httpx.URL(url).query  # the signed query is unchanged
    assert request.headers["User-Agent"].startswith("CampNetWorkbench-annotation/")
    assert "cookie" not in seen[1].headers


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (302, "redirect_not_allowed", False),
        (404, "http_404", False),
        (403, "http_403", False),
        (503, "http_503", True),
        (429, "http_429", True),
        (204, "http_204", False),
    ],
)
def test_status_handling(status: int, code: str, retryable: bool) -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(status, headers={"Location": "/x"})
    )
    with _client(transport) as client, pytest.raises(FetchError) as caught:
        fetch_image(client, cdn_url("a"), lambda host: [GLOBAL_IP])
    assert (caught.value.code, caught.value.retryable) == (code, retryable)


def test_size_cap_format_and_decode_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(body: bytes) -> str:
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))
        with _client(transport) as client:
            return _code(lambda: fetch_image(client, cdn_url("a"), lambda host: [GLOBAL_IP]))

    assert run(b"<html>not an image</html>") == "unsupported_format"
    assert run(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40) == "decode_failed"
    monkeypatch.setattr(fetch, "MAX_BYTES", 100)
    assert run(jpeg_bytes(size=(64, 64))) == "too_large"


def test_dns_failure_is_retryable() -> None:
    def broken(host: str) -> list[str]:
        raise OSError("no network")

    with _client(httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        with pytest.raises(FetchError) as caught:
            fetch_image(client, cdn_url("a"), broken)
    assert (caught.value.code, caught.value.retryable) == ("dns_failed", True)
