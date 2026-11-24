"""``apify.facebook_posts`` v1: the Apify Facebook posts scraper (M2 plan §4 step 4a).

Field names come from the actor's public README example, checked 2026-11-24. Unknown fields
stay only in ``raw_records.payload``. The mapping rules, and why, are in the plan; in short:

- JSON ``null`` counts as absent. Nothing is coerced: numeric IDs are not turned into strings.
- Only ``postId`` problems and a non-string ``text`` reject the record. Everything else is a
  warning and the value becomes ``None`` (or the media item is skipped).
- Every rule runs for every record, so a rejected record reports all of its issues.
- Issues name a field path, never a value (AGENTS.md rule 6).
- ``media[].ocrText`` is the platform's generated image description, kept as
  ``platform_alt_text``. It is never OCR output.
- ``content_sha256`` covers text, publication time and media references, but no URL: photo
  URLs are signed CDN links that change between scrapes. Changing it needs a v2 (ADR 0006).
"""

import copy
import math
import re
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Final
from urllib.parse import urlsplit

from app.ingestion.adapters.base import (
    MAX_SOURCE_ID_LENGTH,
    MediaRef,
    NormalizedPost,
    NormalizedRecord,
)
from app.ingestion.issues import Issue, IssueCode, Severity
from app.ingestion.parsers import canonical_json_sha256

ADAPTER_ID: Final = "apify.facebook_posts"
VERSION: Final = 1
SOURCE_PLATFORM: Final = "facebook"

# Fixed, so normalizing a record never depends on the clock.
EARLIEST = datetime(2004, 1, 1, tzinfo=UTC)
LATEST_EXCLUSIVE = datetime(2100, 1, 1, tzinfo=UTC)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MAX_MISMATCH = timedelta(seconds=1)
MAX_PG_INTEGER = 2**31 - 1

# datetime.fromisoformat accepts much more than ISO 8601 (other separators, basic format, week
# dates, hour-only, 24:00). Only this grammar reaches it. [0-9], not \d: \d matches Bengali digits.
_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})?)?"
)
_REACTION_COUNT = re.compile(r"reaction[A-Z][A-Za-z]*Count")
_ENGAGEMENT_KEYS = ("likes", "comments", "shares", "topReactionsCount", "viewsCount")
# (metadata key, source key), copied verbatim when present.
_METADATA_KEYS = (
    ("time_original", "time"),
    ("timestamp_original", "timestamp"),
    ("page_name", "pageName"),
    ("page_url", "facebookUrl"),
    ("top_level_url", "topLevelUrl"),
    ("facebook_id", "facebookId"),
    ("link", "link"),
    ("input_url", "inputUrl"),
)


def _warning(code: IssueCode, path: str) -> Issue:
    return Issue(code, Severity.WARNING, path)


def _is_int(value: object) -> bool:
    return type(value) is int  # bool is a subclass of int: not accepted


def _check_id(value: object, path: str, severity: Severity) -> tuple[str | None, Issue | None]:
    """A present ID value: a non-blank string of at most 256 code points, used verbatim."""
    if not isinstance(value, str):
        return None, Issue(IssueCode.INVALID_TYPE, severity, path)
    if not value.strip():
        return None, Issue(IssueCode.BLANK_VALUE, severity, path)
    if len(value) > MAX_SOURCE_ID_LENGTH:
        return None, Issue(IssueCode.VALUE_TOO_LONG, severity, path)
    return value, None


def is_valid_url(value: object) -> bool:
    """http(s) URL with a host and no whitespace or control/format/private-use characters."""
    if not isinstance(value, str):
        return False
    for ch in value:
        if ch.isspace() or unicodedata.category(ch).startswith("C"):
            return False
    try:
        parts = urlsplit(value)
        hostname = parts.hostname
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(hostname)


def _in_range(instant: datetime) -> bool:
    if instant.tzinfo is None:  # naive: compare wall-clock values
        return EARLIEST.replace(tzinfo=None) <= instant < LATEST_EXCLUSIVE.replace(tzinfo=None)
    return EARLIEST <= instant < LATEST_EXCLUSIVE


def _parse_time(value: object) -> tuple[datetime | None, Issue | None]:
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        return None, _warning(IssueCode.INVALID_TIMESTAMP, "time")
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC)
    except ValueError, OverflowError:
        return None, _warning(IssueCode.INVALID_TIMESTAMP, "time")
    if not _in_range(parsed):
        return None, _warning(IssueCode.INVALID_TIMESTAMP, "time")
    if parsed.tzinfo is None:
        return None, _warning(IssueCode.NAIVE_TIMESTAMP, "time")
    return parsed, None


def _parse_timestamp(value: object) -> tuple[datetime | None, Issue | None]:
    invalid = _warning(IssueCode.INVALID_TIMESTAMP, "timestamp")
    if not (_is_int(value) or type(value) is float):
        return None, invalid
    assert isinstance(value, int | float)
    if isinstance(value, float) and not math.isfinite(value):
        return None, invalid
    try:
        instant = EPOCH + timedelta(seconds=value)
    except OverflowError, ValueError:
        return None, invalid
    if not _in_range(instant):
        return None, invalid
    return instant, None


def _published_at(payload: Mapping[str, object], issues: list[Issue]) -> datetime | None:
    time_value = payload.get("time")
    timestamp_value = payload.get("timestamp")
    from_time = from_timestamp = None
    if time_value is not None:
        from_time, issue = _parse_time(time_value)
        if issue:
            issues.append(issue)
    if timestamp_value is not None:
        from_timestamp, issue = _parse_timestamp(timestamp_value)
        if issue:
            issues.append(issue)
    if from_time is not None:
        if from_timestamp is not None and abs(from_time - from_timestamp) > MAX_MISMATCH:
            issues.append(_warning(IssueCode.TIMESTAMP_MISMATCH, "timestamp"))
        return from_time
    if from_timestamp is not None:
        return from_timestamp
    if time_value is None and timestamp_value is None:
        issues.append(_warning(IssueCode.MISSING_TIMESTAMP, "time"))
    return None


def _author_ref(payload: Mapping[str, object], issues: list[Issue]) -> str | None:
    user = payload.get("user")
    if user is None:
        issues.append(_warning(IssueCode.MISSING_AUTHOR, "user.id"))
        return None
    if not isinstance(user, Mapping):
        issues.append(_warning(IssueCode.INVALID_TYPE, "user"))
        return None
    user_id = user.get("id")
    if user_id is None:
        issues.append(_warning(IssueCode.MISSING_AUTHOR, "user.id"))
        return None
    author_ref, issue = _check_id(user_id, "user.id", Severity.WARNING)
    if issue:
        issues.append(issue)
    return author_ref


def _source_metadata(payload: Mapping[str, object]) -> dict[str, object]:
    metadata: dict[str, object] = {"adapter": ADAPTER_ID, "adapter_version": VERSION}
    for target, source in _METADATA_KEYS:
        value = payload.get(source)
        if value is not None:
            metadata[target] = copy.deepcopy(value)
    user = payload.get("user")
    if isinstance(user, Mapping) and user.get("name") is not None:
        metadata["author_name"] = copy.deepcopy(user["name"])
    engagement: dict[str, object] = {}
    for key, value in payload.items():
        if value is None:
            continue
        if key in _ENGAGEMENT_KEYS or _REACTION_COUNT.fullmatch(key):
            engagement[key] = copy.deepcopy(value)
    if engagement:
        metadata["engagement"] = engagement
    return metadata


def _dimension(image: Mapping[str, object], key: str, path: str, issues: list[Issue]) -> int | None:
    value = image.get(key)
    if value is None:
        return None
    if isinstance(value, int) and _is_int(value) and 1 <= value <= MAX_PG_INTEGER:
        return value
    issues.append(_warning(IssueCode.INVALID_TYPE, f"{path}.{key}"))
    return None


def _photo_url(
    item: Mapping[str, object], image: Mapping[str, object] | None, path: str, issues: list[Issue]
) -> str | None:
    candidates: list[tuple[object, str]] = []
    if image is not None:
        candidates.append((image.get("uri"), f"{path}.photo_image.uri"))
    candidates.append((item.get("thumbnail"), f"{path}.thumbnail"))
    for value, value_path in candidates:
        if value is None:
            continue
        if is_valid_url(value):
            assert isinstance(value, str)
            return value
        issues.append(_warning(IssueCode.INVALID_URL, value_path))
    return None


def _media(payload: Mapping[str, object], issues: list[Issue]) -> tuple[MediaRef, ...]:
    media = payload.get("media")
    if media is None:
        return ()
    if not isinstance(media, list):
        issues.append(_warning(IssueCode.INVALID_TYPE, "media"))
        return ()
    refs: list[MediaRef] = []
    seen_ids: set[str] = set()
    for position, item in enumerate(media):
        path = f"media[{position}]"
        if not isinstance(item, Mapping):
            issues.append(_warning(IssueCode.INVALID_TYPE, path))
            continue
        if item.get("__typename") != "Photo":
            issues.append(_warning(IssueCode.UNSUPPORTED_MEDIA_TYPE, f"{path}.__typename"))
            continue
        media_id: str | None = None
        raw_id = item.get("id")
        if raw_id is not None:
            media_id, issue = _check_id(raw_id, f"{path}.id", Severity.WARNING)
            if issue:
                issues.append(issue)
        if media_id is not None:
            if media_id in seen_ids:
                issues.append(_warning(IssueCode.DUPLICATE_MEDIA_ID, f"{path}.id"))
                continue
            seen_ids.add(media_id)
        image: Mapping[str, object] | None = None
        raw_image = item.get("photo_image")
        if isinstance(raw_image, Mapping):
            image = raw_image
        elif raw_image is not None:
            issues.append(_warning(IssueCode.INVALID_TYPE, f"{path}.photo_image"))
        source_url = _photo_url(item, image, path, issues)
        width = height = None
        if image is not None:
            width = _dimension(image, "width", f"{path}.photo_image", issues)
            height = _dimension(image, "height", f"{path}.photo_image", issues)
        metadata: dict[str, object] = {}
        for target, source in (("platform_alt_text", "ocrText"), ("permalink", "url")):
            value = item.get(source)
            if value is not None:
                metadata[target] = copy.deepcopy(value)
        refs.append(
            MediaRef(
                position=position,
                source_media_id=media_id,
                source_url=source_url,
                media_type="image",
                declared_width=width,
                declared_height=height,
                source_metadata=metadata,
            )
        )
    return tuple(refs)


def content_fingerprint(
    payload: Mapping[str, object], text: str | None, published_at: datetime | None
) -> str:
    """SHA-256 of the normalized content: text, time and media references. No URLs."""
    media = payload.get("media")
    references: list[list[object]] = []
    if isinstance(media, list):
        for position, item in enumerate(media):
            typename = media_id = None
            if isinstance(item, Mapping):
                if isinstance(item.get("__typename"), str):
                    typename = item["__typename"]
                if isinstance(item.get("id"), str):
                    media_id = item["id"]
            references.append([position, typename, media_id])
    return canonical_json_sha256(
        {
            "text": text,
            "published_at": published_at.isoformat() if published_at else None,
            "media": references,
        }
    )


class ApifyFacebookPostsV1:
    adapter_id: str = ADAPTER_ID
    version: int = VERSION
    source_platform: str = SOURCE_PLATFORM

    def normalize(self, payload: Mapping[str, object]) -> NormalizedRecord:
        issues: list[Issue] = []

        source_record_id: str | None = None
        post_id = payload.get("postId")
        if post_id is None:
            issues.append(Issue(IssueCode.MISSING_FIELD, Severity.ERROR, "postId"))
        else:
            source_record_id, issue = _check_id(post_id, "postId", Severity.ERROR)
            if issue:
                issues.append(issue)

        text = payload.get("text")
        if text is not None and not isinstance(text, str):
            issues.append(Issue(IssueCode.INVALID_TYPE, Severity.ERROR, "text"))
            text = None

        source_url = payload.get("url")
        if source_url is not None and not is_valid_url(source_url):
            issues.append(_warning(IssueCode.INVALID_URL, "url"))
            source_url = None

        published_at = _published_at(payload, issues)
        author_ref = _author_ref(payload, issues)
        metadata = _source_metadata(payload)
        media = _media(payload, issues)

        if any(issue.severity is Severity.ERROR for issue in issues):
            return NormalizedRecord(source_record_id, None, (), tuple(issues), None)
        assert text is None or isinstance(text, str)
        assert source_url is None or isinstance(source_url, str)
        post = NormalizedPost(
            source_url=source_url,
            published_at=published_at,
            text_original=text,
            author_ref=author_ref,
            source_metadata=metadata,
        )
        fingerprint = content_fingerprint(payload, text, published_at)
        return NormalizedRecord(source_record_id, post, media, tuple(issues), fingerprint)
