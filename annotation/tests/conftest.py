"""Synthetic helpers only: no real posts, URLs or images (AGENTS.md rule 1)."""

from __future__ import annotations

import io

from PIL import Image

GLOBAL_IP = "157.240.0.10"  # any globally routable address; tests never open a connection


def png_bytes(color: tuple[int, int, int] = (200, 30, 30), size: tuple[int, int] = (4, 3)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def jpeg_bytes(
    color: tuple[int, int, int] = (30, 30, 200), size: tuple[int, int] = (5, 2)
) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    return buffer.getvalue()


def cdn_url(name: str, oe: int | None = None) -> str:
    query = "_nc_sid=synthetic&oh=00_synthetic" + (f"&oe={oe:X}" if oe is not None else "")
    return f"https://scontent.synthetic-1.fbcdn.net/v/t39/{name}.jpg?{query}"
