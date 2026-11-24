"""``apify.facebook_posts`` v1 mapping, fingerprint and invariants (M2 plan §4 step 4a).

Synthetic data only (AGENTS.md rule 1): field names from the actor's README, invented values.
"""

import copy
import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from app.ingestion.adapters import (
    MediaRef,
    NormalizedPost,
    NormalizedRecord,
    get_adapter,
)
from app.ingestion.issues import Issue, IssueCode, Severity

ADAPTER = get_adapter("apify.facebook_posts", 1)
DROP = object()  # marks a key to remove from the base record

# Bangla with combining marks, ZWJ (U+200D), ZWNJ (U+200C), emoji and Latin.
MIXED_TEXT = "ক্ষিপ্র‍তা ‌পরীক্ষা 🇧🇩👩🏽‍💻 test কাল্পনিক পোস্ট"
POST_ID = "9000000000000001"
PAGE_ID = "9000000000000099"
PUBLISHED = datetime(2024, 5, 1, 10, 0, tzinfo=UTC)


def _photo(n: int, **overrides: Any) -> dict[str, Any]:
    photo: dict[str, Any] = {
        "__typename": "Photo",
        "id": f"900000000000010{n}",
        "photo_image": {
            "uri": f"https://www.example.com/cdn/photo{n}.jpg?oh=aa&oe=bb",
            "width": 720,
            "height": 480,
        },
        "thumbnail": f"https://www.example.com/cdn/thumb{n}.jpg",
        "url": f"https://www.example.com/photo/?fbid=900000000000010{n}",
        "ocrText": "Synthetic generated description",
    }
    return _apply(photo, overrides)


def _apply(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    for key, value in overrides.items():
        if value is DROP:
            base.pop(key, None)
        else:
            base[key] = value
    return base


def _record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "facebookUrl": "https://www.example.com/synthetic-page-a",
        "postId": POST_ID,
        "pageName": "Synthetic Page A",
        "url": f"https://www.example.com/synthetic-page-a/posts/{POST_ID}",
        "time": "2024-05-01T10:00:00.000Z",
        "timestamp": 1714557600,
        "user": {
            "id": PAGE_ID,
            "name": "Synthetic Page A",
            "profileUrl": "https://www.example.com/p",
        },
        "text": MIXED_TEXT,
        "likes": 12,
        "comments": 3,
        "shares": 1,
        "topReactionsCount": 15,
        "reactionLikeCount": 10,
        "reactionLoveCount": 5,
        "topLevelUrl": f"https://www.example.com/{PAGE_ID}/posts/{POST_ID}",
        "facebookId": PAGE_ID,
        "link": "https://www.example.com/article",
        "inputUrl": "https://www.example.com/synthetic-page-a",
        "feedbackId": "c3ludGhldGlj",
        "collaborators": [],
        "media": [_photo(0), _photo(1)],
    }
    return _apply(record, overrides)


def _normalize(**overrides: Any) -> NormalizedRecord:
    return ADAPTER.normalize(_record(**overrides))


def _issues(result: NormalizedRecord) -> list[tuple[str, str | None]]:
    return [(i.code.value, i.field) for i in result.issues]


def _post(result: NormalizedRecord) -> NormalizedPost:
    assert result.post is not None, _issues(result)
    return result.post


# --- a complete record ----------------------------------------------------------------------


def test_complete_record() -> None:
    result = _normalize()
    assert result.issues == ()
    assert result.source_record_id == POST_ID
    post = _post(result)
    assert post.text_original == MIXED_TEXT
    assert post.text_original.encode() == MIXED_TEXT.encode()
    assert post.published_at == PUBLISHED
    assert post.source_url == f"https://www.example.com/synthetic-page-a/posts/{POST_ID}"
    assert post.author_ref == PAGE_ID
    assert post.source_metadata == {
        "adapter": "apify.facebook_posts",
        "adapter_version": 1,
        "time_original": "2024-05-01T10:00:00.000Z",
        "timestamp_original": 1714557600,
        "page_name": "Synthetic Page A",
        "page_url": "https://www.example.com/synthetic-page-a",
        "top_level_url": f"https://www.example.com/{PAGE_ID}/posts/{POST_ID}",
        "facebook_id": PAGE_ID,
        "link": "https://www.example.com/article",
        "input_url": "https://www.example.com/synthetic-page-a",
        "author_name": "Synthetic Page A",
        "engagement": {
            "likes": 12,
            "comments": 3,
            "shares": 1,
            "topReactionsCount": 15,
            "reactionLikeCount": 10,
            "reactionLoveCount": 5,
        },
    }
    assert result.media == tuple(
        MediaRef(
            position=n,
            source_media_id=f"900000000000010{n}",
            source_url=f"https://www.example.com/cdn/photo{n}.jpg?oh=aa&oe=bb",
            media_type="image",
            declared_width=720,
            declared_height=480,
            source_metadata={
                "platform_alt_text": "Synthetic generated description",
                "permalink": f"https://www.example.com/photo/?fbid=900000000000010{n}",
            },
        )
        for n in (0, 1)
    )


# --- postId and text (errors) ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (DROP, "missing_field"),
        (None, "missing_field"),
        (9000000000000001, "invalid_type"),
        (True, "invalid_type"),
        ("", "blank_value"),
        (" \t", "blank_value"),
        ("9" * 257, "value_too_long"),
    ],
)
def test_bad_post_id_rejects_the_record(value: object, code: str) -> None:
    result = _normalize(postId=value)
    assert _issues(result) == [(code, "postId")]
    assert result.issues[0].severity is Severity.ERROR
    assert result.source_record_id is None
    assert result.post is None and result.media == () and result.content_sha256 is None


@pytest.mark.parametrize("value", ["9" * 256, " 9001 "])
def test_post_id_is_kept_verbatim(value: str) -> None:
    assert _normalize(postId=value).source_record_id == value


def test_rejected_record_keeps_its_source_id() -> None:
    result = _normalize(text=["not a string"])
    assert _issues(result) == [("invalid_type", "text")]
    assert result.source_record_id == POST_ID
    assert result.post is None and result.media == () and result.content_sha256 is None


@pytest.mark.parametrize(("value", "expected"), [(DROP, None), (None, None), ("", "")])
def test_text_absent_or_empty(value: object, expected: str | None) -> None:
    assert _post(_normalize(text=value)).text_original == expected


# --- url ------------------------------------------------------------------------------------


@pytest.mark.parametrize("url", ["http://www.example.com/a", "HTTPS://www.example.com/a?b=1"])
def test_valid_url(url: str) -> None:
    assert _post(_normalize(url=url)).source_url == url


@pytest.mark.parametrize(
    "url",
    [
        "ftp://www.example.com/a",
        "javascript:alert(1)",
        "/relative/path",
        "https://",
        " https://www.example.com/a",
        "https://www.example.com/a\nb",
        "https://exa mple.com/a",
        "https://www.example.com/a\u0085b",
        "https://www.example.com/a b",
        "https://www.example.com/ক‌খ",  # ZWNJ (Cf): known, documented behaviour
        "https://[::1",
        42,
    ],
)
def test_invalid_url_is_a_warning(url: object) -> None:
    result = _normalize(url=url)
    assert _issues(result) == [("invalid_url", "url")]
    assert result.issues[0].severity is Severity.WARNING
    assert _post(result).source_url is None


# --- published_at ---------------------------------------------------------------------------

T_ISSUE = ("invalid_timestamp", "time")
TS_ISSUE = ("invalid_timestamp", "timestamp")
NAIVE = ("naive_timestamp", "time")
MISMATCH = ("timestamp_mismatch", "timestamp")
MISSING = ("missing_timestamp", "time")
TS = 1714557600  # PUBLISHED as epoch seconds


@pytest.mark.parametrize(
    ("time", "timestamp", "expected", "issues"),
    [
        ("2024-05-01T10:00:00Z", DROP, PUBLISHED, []),
        ("2024-05-01T16:00:00+06:00", DROP, PUBLISHED, []),
        ("2024-05-01T10:00:00.123456Z", DROP, PUBLISHED.replace(microsecond=123456), []),
        ("2024-05-01T10:00:00.123456789Z", DROP, PUBLISHED.replace(microsecond=123456), []),
        ("2004-01-01T00:00:00Z", DROP, datetime(2004, 1, 1, tzinfo=UTC), []),
        ("2024-05-01T10:00:00", DROP, None, [NAIVE]),
        ("2024-05-01", DROP, None, [NAIVE]),
        ("2024-05-01T10:00:00", TS, PUBLISHED, [NAIVE]),
        ("2003-12-31T10:00:00", DROP, None, [T_ISSUE]),  # naive and out of range
        ("2100-01-01T00:00:00Z", DROP, None, [T_ISSUE]),
        ("2003-12-31T23:59:59Z", TS, PUBLISHED, [T_ISSUE]),
        ("yesterday", DROP, None, [T_ISSUE]),
        (1714557600, DROP, None, [T_ISSUE]),
        ("2023-11-15X10:00:00Z", DROP, None, [T_ISSUE]),
        ("20231115T100000Z", DROP, None, [T_ISSUE]),
        ("2023-W46-3", DROP, None, [T_ISSUE]),
        ("2023-11-15T10", DROP, None, [T_ISSUE]),
        ("2023-11-15T10:00:00 Z", DROP, None, [T_ISSUE]),
        ("2023-11-15T24:00:00Z", DROP, None, [T_ISSUE]),
        ("2023-11-15T10:60:00Z", DROP, None, [T_ISSUE]),
        ("২০২৩-১১-১৫", DROP, None, [T_ISSUE]),
        ("2023-02-30", DROP, None, [T_ISSUE]),
        ("2023-11-15T10:00:00+24:00", DROP, None, [T_ISSUE]),
        ("0001-01-01T00:00:00+06:00", DROP, None, [T_ISSUE]),
        (DROP, TS, PUBLISHED, []),
        (DROP, TS + 0.5, PUBLISHED + timedelta(milliseconds=500), []),
        (DROP, True, None, [TS_ISSUE]),
        (DROP, "1714557600", None, [TS_ISSUE]),
        (DROP, TS * 1000, None, [TS_ISSUE]),  # milliseconds: out of range
        (DROP, 10**30, None, [TS_ISSUE]),
        (DROP, float("inf"), None, [TS_ISSUE]),
        ("2024-05-01T10:00:01Z", TS, PUBLISHED + timedelta(seconds=1), []),
        ("2024-05-01T10:00:02Z", TS, PUBLISHED + timedelta(seconds=2), [MISMATCH]),
        ("bad", "bad", None, [T_ISSUE, TS_ISSUE]),
        (DROP, DROP, None, [MISSING]),
        (None, None, None, [MISSING]),
    ],
)
def test_published_at(
    time: object, timestamp: object, expected: datetime | None, issues: list[tuple[str, str]]
) -> None:
    result = _normalize(time=time, timestamp=timestamp)
    assert _issues(result) == issues
    published_at = _post(result).published_at
    assert published_at == expected
    if published_at is not None:
        assert published_at.tzinfo is UTC


# --- author_ref -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("user", "issues"),
    [
        (DROP, [("missing_author", "user.id")]),
        (None, [("missing_author", "user.id")]),
        (["x"], [("invalid_type", "user")]),
        ({"name": "Synthetic"}, [("missing_author", "user.id")]),
        ({"id": None}, [("missing_author", "user.id")]),
        ({"id": 9000000000000099}, [("invalid_type", "user.id")]),
        ({"id": "  "}, [("blank_value", "user.id")]),
        ({"id": "9" * 257}, [("value_too_long", "user.id")]),
    ],
)
def test_author_problems_are_warnings(user: object, issues: list[tuple[str, str]]) -> None:
    result = _normalize(user=user)
    assert _issues(result) == issues
    assert _post(result).author_ref is None


def test_no_fallback_to_facebook_id() -> None:
    post = _post(_normalize(user=DROP))
    assert post.author_ref is None
    assert post.source_metadata["facebook_id"] == PAGE_ID


# --- source_metadata ------------------------------------------------------------------------


def test_metadata_has_only_present_keys() -> None:
    metadata = _post(
        _normalize(
            pageName=None,
            link=DROP,
            likes="12",  # copied verbatim, not validated
            reactionSadCount=2,
            reactionsFoo=1,
            **{"reactionLikeCount\n": 9},
            unknownField="kept only in the raw payload",
        )
    ).source_metadata
    assert "page_name" not in metadata and "link" not in metadata
    assert metadata["engagement"] == {
        "likes": "12",
        "comments": 3,
        "shares": 1,
        "topReactionsCount": 15,
        "reactionLikeCount": 10,
        "reactionLoveCount": 5,
        "reactionSadCount": 2,
    }
    assert "unknownField" not in json.dumps(metadata)
    assert "feedbackId" not in json.dumps(metadata) and "profileUrl" not in json.dumps(metadata)


def test_no_engagement_key_without_counts() -> None:
    keys = (
        "likes",
        "comments",
        "shares",
        "topReactionsCount",
        "reactionLikeCount",
        "reactionLoveCount",
    )
    metadata = _post(_normalize(**dict.fromkeys(keys, DROP))).source_metadata
    assert "engagement" not in metadata


def test_invalid_time_values_are_kept_as_originals() -> None:
    metadata = _post(_normalize(time="bad", timestamp=True)).source_metadata
    assert metadata["time_original"] == "bad" and metadata["timestamp_original"] is True


# --- media ----------------------------------------------------------------------------------


def test_skipped_media_leave_gaps() -> None:
    video = {"__typename": "Video", "id": "9000000000000200"}
    result = _normalize(media=[_photo(0), video, _photo(2)])
    assert [m.position for m in result.media] == [0, 2]
    assert _issues(result) == [("unsupported_media_type", "media[1].__typename")]


@pytest.mark.parametrize(
    ("media", "issues"),
    [
        (DROP, []),
        ({"not": "a list"}, [("invalid_type", "media")]),
        (["x"], [("invalid_type", "media[0]")]),
        ([{"id": "9000000000000100"}], [("unsupported_media_type", "media[0].__typename")]),
    ],
)
def test_media_without_refs(media: object, issues: list[tuple[str, str]]) -> None:
    result = _normalize(media=media)
    assert _issues(result) == issues
    assert result.media == ()


def test_repeated_media_id_is_skipped() -> None:
    repeat = _photo(0, photo_image="broken", thumbnail="broken")  # no issues past the id
    result = _normalize(media=[_photo(0), repeat])
    assert [m.position for m in result.media] == [0]
    assert _issues(result) == [("duplicate_media_id", "media[1].id")]


@pytest.mark.parametrize(
    ("photo_id", "issues"),
    [
        (DROP, []),
        (9000000000000100, [("invalid_type", "media[0].id")]),
        ("", [("blank_value", "media[0].id")]),
        ("9" * 257, [("value_too_long", "media[0].id")]),
    ],
)
def test_media_id_problems(photo_id: object, issues: list[tuple[str, str]]) -> None:
    result = _normalize(media=[_photo(0, id=photo_id)])
    assert _issues(result) == issues
    assert result.media[0].source_media_id is None


def _image(uri: object = DROP) -> dict[str, Any]:
    return _apply({"width": 720, "height": 480}, {"uri": uri})


@pytest.mark.parametrize(
    ("image", "thumbnail", "expected", "issues"),
    [
        (
            _image("bad"),
            "https://www.example.com/t.jpg",
            "https://www.example.com/t.jpg",
            [("invalid_url", "media[0].photo_image.uri")],
        ),
        (_image(), "https://www.example.com/t.jpg", "https://www.example.com/t.jpg", []),
        (_image("https://www.example.com/p.jpg"), "bad", "https://www.example.com/p.jpg", []),
        (_image("bad"), DROP, None, [("invalid_url", "media[0].photo_image.uri")]),
        ("broken", DROP, None, [("invalid_type", "media[0].photo_image")]),
    ],
)
def test_media_source_url(
    image: object, thumbnail: object, expected: str | None, issues: list[tuple[str, str]]
) -> None:
    result = _normalize(media=[_photo(0, photo_image=image, thumbnail=thumbnail)])
    assert _issues(result) == issues
    assert result.media[0].source_url == expected


@pytest.mark.parametrize("width", [True, 0, -1, "720", 7.5, 2**31, 10**12])
def test_bad_dimensions(width: object) -> None:
    image = {"uri": "https://www.example.com/p.jpg", "width": width, "height": 2**31 - 1}
    result = _normalize(media=[_photo(0, photo_image=image)])
    assert _issues(result) == [("invalid_type", "media[0].photo_image.width")]
    assert result.media[0].declared_width is None
    assert result.media[0].declared_height == 2**31 - 1


def test_every_row_is_evaluated() -> None:
    result = _normalize(
        postId=5,
        text=5,
        url="ftp://www.example.com",
        time="bad",
        timestamp="bad",
        user=[],
        media=[
            5,
            {"__typename": "Video"},
            {"__typename": "Photo", "id": 5, "photo_image": [], "thumbnail": "bad"},
        ],
    )
    assert result.issues == (
        Issue(IssueCode.INVALID_TYPE, Severity.ERROR, "postId"),
        Issue(IssueCode.INVALID_TYPE, Severity.ERROR, "text"),
        Issue(IssueCode.INVALID_URL, Severity.WARNING, "url"),
        Issue(IssueCode.INVALID_TIMESTAMP, Severity.WARNING, "time"),
        Issue(IssueCode.INVALID_TIMESTAMP, Severity.WARNING, "timestamp"),
        Issue(IssueCode.INVALID_TYPE, Severity.WARNING, "user"),
        Issue(IssueCode.INVALID_TYPE, Severity.WARNING, "media[0]"),
        Issue(IssueCode.UNSUPPORTED_MEDIA_TYPE, Severity.WARNING, "media[1].__typename"),
        Issue(IssueCode.INVALID_TYPE, Severity.WARNING, "media[2].id"),
        Issue(IssueCode.INVALID_TYPE, Severity.WARNING, "media[2].photo_image"),
        Issue(IssueCode.INVALID_URL, Severity.WARNING, "media[2].thumbnail"),
    )
    assert result.post is None and result.media == ()


# --- fingerprint ----------------------------------------------------------------------------


def _fingerprint(**overrides: Any) -> str | None:
    return _normalize(**overrides).content_sha256


def test_golden_fingerprint() -> None:
    # Pinned: a change here means the v1 definition changed, which needs a v2 adapter (ADR 0006).
    # The canonical JSON is written out by hand, so the test doesn't just repeat the code.
    canonical = (
        '{"media":[[0,"Photo","9000000000000100"],[1,"Photo","9000000000000101"]],'
        f'"published_at":"2024-05-01T10:00:00+00:00","text":"{MIXED_TEXT}"}}'
    )
    expected = "bcfe669ebbc1eb2a81f0b08050bed6c48ee014b4613c4262dbff4c8f8a36a079"
    assert hashlib.sha256(canonical.encode()).hexdigest() == expected
    assert _fingerprint() == expected


@pytest.mark.parametrize(
    "overrides",
    [
        {"likes": 999, "reactionLikeCount": 1, "shares": DROP},
        {
            "media": [
                _photo(0, photo_image=_image("https://www.example.com/new.jpg"), thumbnail="x"),
                _photo(1),
            ]
        },
        {"url": "https://www.example.com/other"},
        {"pageName": "Renamed", "facebookUrl": DROP},
        {"media": [_photo(0, ocrText="other"), _photo(1)]},
        {"user": {"id": "9000000000000098"}},
        {"time": DROP},  # same instant from timestamp alone
        {"time": "2024-05-01T16:00:00+06:00"},
    ],
)
def test_fingerprint_ignores(overrides: dict[str, Any]) -> None:
    assert _fingerprint(**overrides) == _fingerprint()


@pytest.mark.parametrize(
    "overrides",
    [
        {"text": MIXED_TEXT + "!"},
        {"text": ""},
        {"time": "2024-05-01T10:00:05Z", "timestamp": DROP},
        {"media": [_photo(0, id="9000000000000109"), _photo(1)]},
        {"media": [_photo(0), _photo(1), {"__typename": "Video", "id": "9000000000000200"}]},
        {"media": [_photo(1), _photo(0)]},
        {"media": [_photo(0), _photo(1), _photo(0)]},  # a duplicate-id item still counts
    ],
)
def test_fingerprint_changes(overrides: dict[str, Any]) -> None:
    assert _fingerprint(**overrides) != _fingerprint()


def test_fingerprint_null_equals_absent() -> None:
    assert _fingerprint(text=None) == _fingerprint(text=DROP)
    assert _fingerprint(media={"not": "a list"}) == _fingerprint(media=DROP)


# --- purity and rule 6 ----------------------------------------------------------------------


def test_input_is_not_mutated_or_aliased() -> None:
    payload = _record()
    before = copy.deepcopy(payload)
    first = ADAPTER.normalize(payload)
    assert payload == before
    post = _post(first)
    engagement = post.source_metadata["engagement"]
    assert isinstance(engagement, dict)
    engagement["likes"] = -1
    first.media[0].source_metadata["permalink"] = "changed"
    assert payload == before
    assert ADAPTER.normalize(payload) == ADAPTER.normalize(copy.deepcopy(before))


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def test_issues_contain_no_values() -> None:
    payload = _record(
        postId="secret-" + "9" * 300,
        text=["secret text"],
        url="ftp://secret.example.com",
        time="secret-time",
        user={"id": "secret-" + "9" * 300},
        media=[{"__typename": "Photo", "id": "secret-media", "thumbnail": "secret-thumb"}],
    )
    issues = json.dumps(
        [i.to_json() for i in ADAPTER.normalize(payload).issues], ensure_ascii=False
    )
    for value in _strings(payload):
        if len(value) > 5:
            assert value not in issues


def test_repr_has_no_content() -> None:
    result = _normalize()
    text = repr(result)
    for value in (MIXED_TEXT, PAGE_ID, "https://www.example.com", "Synthetic"):
        assert value not in text


# --- NormalizedRecord invariants ------------------------------------------------------------

MARKER = "MARKER-VALUE"
GOOD_HASH = "0" * 64
ERROR = Issue(IssueCode.INVALID_TYPE, Severity.ERROR, "text")


def _post_with(published_at: datetime | None = PUBLISHED) -> NormalizedPost:
    return NormalizedPost(MARKER, published_at, MARKER, MARKER, {"k": MARKER})


def _media_ref() -> MediaRef:
    return MediaRef(0, MARKER, MARKER, "image", None, None, {})


@pytest.mark.parametrize(
    "fields",
    [
        {"post": _post_with(), "issues": (ERROR,)},  # error but a post
        {"post": None, "content_sha256": None},  # no error but no post
        {"content_sha256": None},  # post without hash
        {"post": None, "issues": (ERROR,), "media": (_media_ref(),)},  # rejected with media
        {"source_record_id": None},
        {"content_sha256": MARKER},
        {"content_sha256": "A" * 64},
        {"source_record_id": "   "},
        {"source_record_id": MARKER * 30},
        {"post": _post_with(datetime(2024, 5, 1, 10, 0))},  # naive
        {"post": _post_with(datetime(2024, 5, 1, 16, 0, tzinfo=timezone(timedelta(hours=6))))},
    ],
)
def test_invariants(fields: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "source_record_id": POST_ID,
        "post": _post_with(),
        "media": (),
        "issues": (),
        "content_sha256": GOOD_HASH,
    }
    with pytest.raises(ValueError) as excinfo:
        NormalizedRecord(**(base | fields))
    assert MARKER not in str(excinfo.value)
