"""Synthetic ``apify.facebook_posts`` records shared by tests (M2 plan step 5; AGENTS.md rule 1).

Field names come from the actor's README; every value is invented. The helper names keep their
leading underscore: they were moved here from the adapter's unit tests without renaming, and are
imported across test modules on purpose.
"""

from datetime import UTC, datetime
from typing import Any

DROP = object()  # marks a key to remove from the base record

# Bangla with combining marks, ZWJ (U+200D), ZWNJ (U+200C), emoji and Latin.
MIXED_TEXT = "ক্ষিপ্র‍তা ‌পরীক্ষা 🇧🇩👩🏽‍💻 test কাল্পনিক পোস্ট"
assert "‍" in MIXED_TEXT and "‌" in MIXED_TEXT  # guard against editors stripping them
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
