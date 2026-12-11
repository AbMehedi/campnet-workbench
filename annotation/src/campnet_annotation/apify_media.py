"""Find every image a post showed in an Apify Facebook-posts export.

Photos come from ``media[].photo_image.uri`` (falling back to ``media[].thumbnail``), as in the
Workbench adapter v1. Video thumbnails (``thumbnailImage``) and link-preview images
(``large_share_image``) are taken too, because the dataset keeps every image a post showed
(real-export findings, 2026-12-10). Their exact shape is not confirmed yet, so a plain URL string
and a mapping with ``uri`` or ``url`` are both accepted. Whatever is not recognised is counted
by ``__typename``, a GraphQL type name, never content.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

# (field, kind) in priority order: the first one present on a media item wins.
_IMAGE_FIELDS: tuple[tuple[str, str], ...] = (
    ("photo_image", "photo"),
    ("thumbnailImage", "video_thumbnail"),
    ("large_share_image", "link_preview"),
    ("image", "image"),
)
_THUMBNAIL_KIND = {"Photo": "photo", "Video": "video_thumbnail"}


@dataclass(frozen=True)
class ImageRef:
    """One image of one post. ``url`` is used exactly as given (signed links, ADR 0008 §5)."""

    post_id: str
    media_index: int
    kind: str
    source_field: str
    typename: str | None
    media_id: str | None
    url: str
    declared_width: int | None
    declared_height: int | None

    @property
    def key(self) -> tuple[str, int, str]:
        return (self.post_id, self.media_index, self.source_field)


@dataclass
class ExtractStats:
    posts: int = 0
    posts_without_id: int = 0
    unparseable_lines: int = 0
    media_items: int = 0
    images: Counter[str] = field(default_factory=Counter)  # by kind
    typenames: Counter[str] = field(default_factory=Counter)  # all media items
    no_image: Counter[str] = field(default_factory=Counter)  # by typename


def iter_records(path: Path) -> Iterator[object]:
    """Records of a JSON array export or a JSONL export (by file suffix)."""
    if path.suffix.lower() == ".jsonl":
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        yield _UNPARSEABLE
        return
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError("a JSON export must be an array of posts")
    yield from data


_UNPARSEABLE = object()


def extract_images(records: Iterator[object], stats: ExtractStats) -> list[ImageRef]:
    refs: list[ImageRef] = []
    for record in records:
        if record is _UNPARSEABLE:
            stats.unparseable_lines += 1
            continue
        if not isinstance(record, Mapping):
            continue
        stats.posts += 1
        post_id = record.get("postId")
        if not isinstance(post_id, str) or not post_id.strip():
            stats.posts_without_id += 1
            continue
        media = record.get("media")
        if not isinstance(media, list):
            continue
        for index, item in enumerate(media):
            stats.media_items += 1
            if not isinstance(item, Mapping):
                stats.no_image["<not an object>"] += 1
                continue
            typename = item.get("__typename")
            typename = typename if isinstance(typename, str) else None
            stats.typenames[typename or "<missing>"] += 1
            ref = _image_of(post_id, index, item, typename)
            if ref is None:
                stats.no_image[typename or "<missing>"] += 1
            else:
                stats.images[ref.kind] += 1
                refs.append(ref)
    return refs


def _image_of(
    post_id: str, index: int, item: Mapping[str, object], typename: str | None
) -> ImageRef | None:
    raw_id = item.get("id")
    media_id = raw_id if isinstance(raw_id, str) else None
    for name, kind in _IMAGE_FIELDS:
        found = _url_and_size(item.get(name))
        if found is not None:
            url, subfield, width, height = found
            source = f"media[].{name}{subfield}"
            return ImageRef(post_id, index, kind, source, typename, media_id, url, width, height)
    thumbnail = item.get("thumbnail")
    if isinstance(thumbnail, str) and thumbnail.startswith("https://"):
        kind = _THUMBNAIL_KIND.get(typename or "", "image")
        source = "media[].thumbnail"
        return ImageRef(post_id, index, kind, source, typename, media_id, thumbnail, None, None)
    return None


def _url_and_size(value: object) -> tuple[str, str, int | None, int | None] | None:
    if isinstance(value, str):
        return (value, "", None, None) if value.startswith("https://") else None
    if not isinstance(value, Mapping):
        return None
    for key in ("uri", "url"):
        url = value.get(key)
        if isinstance(url, str) and url.startswith("https://"):
            return url, f".{key}", _int(value.get("width")), _int(value.get("height"))
    return None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
