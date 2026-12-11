from __future__ import annotations

import json
from pathlib import Path

from conftest import cdn_url

from campnet_annotation.apify_media import ExtractStats, extract_images, iter_records


def _post(post_id: object, *media: object) -> dict[str, object]:
    return {"postId": post_id, "text": "সিন্থেটিক পোস্ট 🙂", "media": list(media)}


def test_finds_photos_video_thumbnails_and_link_previews() -> None:
    records = iter(
        [
            _post(
                "p1",
                {
                    "__typename": "Photo",
                    "id": "m1",
                    "photo_image": {"uri": cdn_url("a"), "width": 640, "height": 480},
                },
                {"__typename": "Photo", "id": "m2", "thumbnail": cdn_url("b")},
                {"__typename": "Video", "thumbnailImage": {"uri": cdn_url("c")}},
                {"__typename": "Video", "thumbnailImage": cdn_url("d")},
                {
                    "__typename": "GenericAttachmentMedia",
                    "large_share_image": {"url": cdn_url("e")},
                },
                {"__typename": "Sticker"},
            )
        ]
    )
    stats = ExtractStats()
    refs = extract_images(records, stats)

    assert [(r.media_index, r.kind, r.source_field) for r in refs] == [
        (0, "photo", "media[].photo_image.uri"),
        (1, "photo", "media[].thumbnail"),
        (2, "video_thumbnail", "media[].thumbnailImage.uri"),
        (3, "video_thumbnail", "media[].thumbnailImage"),
        (4, "link_preview", "media[].large_share_image.url"),
    ]
    assert (refs[0].declared_width, refs[0].declared_height, refs[0].media_id) == (640, 480, "m1")
    assert stats.no_image == {"Sticker": 1}
    assert stats.typenames["Photo"] == 2 and stats.media_items == 6


def test_skips_posts_without_id_and_non_https_links() -> None:
    records = iter(
        [
            _post(None, {"__typename": "Photo", "photo_image": {"uri": cdn_url("a")}}),
            _post("  ", {"__typename": "Photo", "photo_image": {"uri": cdn_url("b")}}),
            _post("p3", {"__typename": "Photo", "photo_image": {"uri": "http://x.fbcdn.net/a"}}),
            "not an object",
        ]
    )
    stats = ExtractStats()
    assert extract_images(records, stats) == []
    assert stats.posts == 3 and stats.posts_without_id == 2
    assert stats.no_image == {"Photo": 1}


def test_reads_json_arrays_and_jsonl_with_a_broken_line(tmp_path: Path) -> None:
    post = _post("p1", {"__typename": "Photo", "photo_image": {"uri": cdn_url("a")}})
    as_json = tmp_path / "export.json"
    as_json.write_text(json.dumps([post], ensure_ascii=False), encoding="utf-8")
    as_jsonl = tmp_path / "export.jsonl"
    as_jsonl.write_text(json.dumps(post, ensure_ascii=False) + "\n{broken\n\n", encoding="utf-8")

    stats = ExtractStats()
    assert len(extract_images(iter_records(as_json), stats)) == 1
    stats = ExtractStats()
    assert len(extract_images(iter_records(as_jsonl), stats)) == 1
    assert stats.unparseable_lines == 1
