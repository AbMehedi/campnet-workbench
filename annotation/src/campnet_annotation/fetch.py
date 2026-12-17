"""Fetch one image under the ADR 0008 rules.

- Only ``https`` URLs on ``fbcdn.net`` or its subdomains, port 443, without user info. The
  allowlist is fixed in code, so no setting can widen it.
- The host is resolved once. If any address is not globally routable, nothing is fetched
  (SSRF). The connection goes to the checked address, with TLS verified and SNI for the original
  host name, so a second DNS answer cannot swap it.
- No redirects, no proxy from the environment, no cookies, an honest User-Agent.
- At most 25 MiB, counted while streaming. The format is recognised from the bytes (JPEG, PNG,
  WebP, GIF) and the image is decoded to verify it. The bytes are kept exactly as received.

Errors carry a short code only, never the URL (ADR 0007: URLs are real data).
"""

from __future__ import annotations

import io
import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import SplitResult, parse_qs, urlsplit

import httpx
from PIL import Image

from campnet_annotation import __version__

ALLOWED_DOMAIN = "fbcdn.net"
MAX_BYTES = 25 * 1024 * 1024
USER_AGENT = f"CampNetWorkbench-annotation/{__version__}"
PERMANENT_STATUSES = frozenset({403, 404, 410})

Resolver = Callable[[str], list[str]]


class FetchError(Exception):
    """A refused or failed fetch. ``code`` is safe to print; there is no URL in it."""

    def __init__(self, code: str, *, retryable: bool = False, retry_after: float | None = None):
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass(frozen=True)
class CheckedImage:
    data: bytes
    format: str  # "jpeg" | "png" | "webp" | "gif"
    width: int
    height: int


def check_url(url: str) -> SplitResult:
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise FetchError("scheme_not_allowed")
    if parts.username is not None or parts.password is not None:
        raise FetchError("userinfo_not_allowed")
    host = (parts.hostname or "").lower()
    if host != ALLOWED_DOMAIN and not host.endswith("." + ALLOWED_DOMAIN):
        raise FetchError("host_not_allowed")
    try:
        port = parts.port
    except ValueError:
        raise FetchError("port_not_allowed") from None
    if port not in (None, 443):
        raise FetchError("port_not_allowed")
    return parts


def oe_expiry(url: str) -> int | None:
    """Expiry of a signed link: the ``oe`` parameter read as hexadecimal Unix seconds."""
    values = parse_qs(urlsplit(url).query, keep_blank_values=True).get("oe")
    if values is None or len(values) != 1:
        return None
    try:
        seconds = int(values[0], 16)
    except ValueError:
        return None
    return seconds if 0 < seconds < 2**34 else None


def system_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def pick_address(addresses: list[str]) -> str:
    """The first address, but only if every resolved address is globally routable."""
    if not addresses:
        raise FetchError("dns_no_address", retryable=True)
    for text in addresses:
        address = ipaddress.ip_address(text.split("%", 1)[0])
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if not address.is_global or address.is_multicast:
            raise FetchError("address_not_allowed")
    return addresses[0]


def get_pinned(client: httpx.Client, parts: SplitResult, address: str) -> bytes:
    """GET the URL from ``address`` with SNI and Host set to the original host name."""
    host = parts.hostname or ""
    netloc = f"[{address}]" if ":" in address else address
    target = f"https://{netloc}{parts.path or '/'}" + (f"?{parts.query}" if parts.query else "")
    request = client.build_request(
        "GET",
        target,
        headers={"Host": host, "User-Agent": USER_AGENT, "Accept": "image/*"},
        extensions={"sni_hostname": host},
    )
    try:
        response = client.send(request, stream=True)
    except httpx.TimeoutException:
        raise FetchError("timeout", retryable=True) from None
    except httpx.TransportError:
        raise FetchError("network_error", retryable=True) from None
    try:
        status = response.status_code
        if 300 <= status < 400:
            raise FetchError("redirect_not_allowed")
        if status in PERMANENT_STATUSES:
            raise FetchError(f"http_{status}")
        if status == 429 or status >= 500:
            raise FetchError(f"http_{status}", retryable=True, retry_after=_retry_after(response))
        if status != 200:
            raise FetchError(f"http_{status}")
        body = bytearray()
        try:
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise FetchError("too_large")
        except httpx.TimeoutException:
            raise FetchError("timeout", retryable=True) from None
        except httpx.TransportError:
            raise FetchError("network_error", retryable=True) from None
        return bytes(body)
    finally:
        response.close()
        client.cookies.clear()


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After", "")
    return float(value) if value.isdigit() else None


def sniff_format(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def check_image(data: bytes) -> CheckedImage:
    fmt = sniff_format(data)
    if fmt is None:
        raise FetchError("unsupported_format")
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            image.load()
    except Image.DecompressionBombError:
        raise FetchError("decode_failed") from None
    except Exception:  # any decoder failure means the file is unusable
        raise FetchError("decode_failed") from None
    return CheckedImage(data, fmt, width, height)


def fetch_image(client: httpx.Client, url: str, resolver: Resolver) -> CheckedImage:
    parts = check_url(url)
    try:
        addresses = resolver(parts.hostname or "")
    except OSError:
        raise FetchError("dns_failed", retryable=True) from None
    address = pick_address(addresses)
    return check_image(get_pinned(client, parts, address))


def make_client() -> httpx.Client:
    # No keep-alive: the pool keys connections by address, not by SNI host name, so a reused
    # connection would carry a second host's request over a TLS session verified for the first.
    # A fresh connection per image keeps one verified TLS session per (host, address).
    return httpx.Client(
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(30.0, connect=10.0),
        headers={"User-Agent": USER_AGENT},
        limits=httpx.Limits(max_keepalive_connections=0),
    )
