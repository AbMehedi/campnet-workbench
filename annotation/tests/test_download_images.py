from __future__ import annotations

import json
import stat
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from conftest import GLOBAL_IP, cdn_url, jpeg_bytes, png_bytes

from campnet_annotation.download_images import RunReport, archive_export, download, format_report

Handler = Callable[[httpx.Request], httpx.Response]

NOW = 1_900_000_000.0  # fixed clock
SOON, LATER = int(NOW) + 3600, int(NOW) + 7200
POST_TEXT = "শোনা যাচ্ছে সিন্থেটিক লেখা"


class Clock:
    def __init__(self) -> None:
        self.t = NOW
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


def _export(tmp_path: Path, posts: list[dict[str, object]], name: str = "export.json") -> Path:
    path = tmp_path / "incoming" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(posts, ensure_ascii=False), encoding="utf-8")
    return path


def _posts() -> list[dict[str, object]]:
    return [
        {
            "postId": "post-later",
            "text": POST_TEXT,
            "media": [{"__typename": "Photo", "photo_image": {"uri": cdn_url("later", oe=LATER)}}],
        },
        {
            "postId": "post-soon",
            "text": POST_TEXT,
            "media": [
                {"__typename": "Video", "thumbnailImage": {"uri": cdn_url("soon", oe=SOON)}},
                {"__typename": "Sticker"},
            ],
        },
        {
            "postId": "post-same-image",
            "text": POST_TEXT,
            "media": [{"__typename": "Photo", "photo_image": {"uri": cdn_url("same", oe=LATER)}}],
        },
    ]


BODIES = {"later": png_bytes(), "soon": jpeg_bytes(), "same": png_bytes()}


def _run(
    tmp_path: Path, export: Path, handler: Handler, clock: Clock, *, dry_run: bool = False
) -> RunReport:
    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        return download(
            export,
            tmp_path / "data",
            client=client,
            resolver=lambda host: [GLOBAL_IP],
            now=clock.now,
            sleep=clock.sleep,
            dry_run=dry_run,
        )


def _manifest(tmp_path: Path) -> list[dict[str, object]]:
    lines = (tmp_path / "data" / "manifests" / "images.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in lines.splitlines()]


def _serve(request: httpx.Request) -> httpx.Response:
    name = request.url.path.rsplit("/", 1)[-1].removesuffix(".jpg")
    return httpx.Response(200, content=BODIES[name])


def test_downloads_soonest_expiry_first_and_writes_once(tmp_path: Path) -> None:
    export = _export(tmp_path, _posts())
    report = _run(tmp_path, export, _serve, Clock())

    records = _manifest(tmp_path)
    assert [r["post_id"] for r in records] == ["post-soon", "post-later", "post-same-image"]
    assert {r["outcome"] for r in records} == {"stored"}
    assert records[0]["kind"] == "video_thumbnail" and records[0]["format"] == "jpeg"
    # Two posts showed the same picture: one file, two manifest lines.
    assert records[1]["sha256"] == records[2]["sha256"]
    files = sorted((tmp_path / "data" / "images").iterdir())
    assert len(files) == 2 and all(f.name.endswith((".png", ".jpg")) for f in files)
    assert all(not f.stat().st_mode & stat.S_IWUSR for f in files)
    raw = tmp_path / "data" / "raw" / "export.json"
    assert raw.read_bytes() == export.read_bytes() and not raw.stat().st_mode & stat.S_IWUSR
    assert report.outcomes == {"stored": 3} and report.new_files == 2

    # A second run finds everything stored and fetches nothing.
    again = _run(tmp_path, export, lambda r: pytest.fail("no request expected"), Clock())
    assert again.already_stored == 3 and len(_manifest(tmp_path)) == 3


def test_expired_links_are_never_fetched(tmp_path: Path) -> None:
    export = _export(tmp_path, _posts()[1:2])
    clock = Clock()
    clock.t = SOON + 1
    _run(tmp_path, export, lambda r: pytest.fail("expired link fetched"), clock)
    (record,) = _manifest(tmp_path)
    assert (record["outcome"], record["reason"], record["attempts"]) == (
        "skipped",
        "link_expired",
        0,
    )


def test_retries_server_errors_with_backoff(tmp_path: Path) -> None:
    export = _export(tmp_path, _posts()[:1])
    answers = iter([httpx.Response(503), httpx.Response(200, content=png_bytes())])
    clock = Clock()
    _run(tmp_path, export, lambda r: next(answers), clock)
    (record,) = _manifest(tmp_path)
    assert (record["outcome"], record["attempts"]) == ("stored", 2)
    assert clock.sleeps == [2.0]


def test_permanent_errors_are_recorded_and_retried_by_a_later_run(tmp_path: Path) -> None:
    export = _export(tmp_path, _posts()[:1])
    _run(tmp_path, export, lambda r: httpx.Response(404), Clock())
    _run(tmp_path, export, _serve, Clock())
    first, second = _manifest(tmp_path)
    assert (first["outcome"], first["reason"], first["attempts"]) == ("failed", "http_404", 1)
    assert second["outcome"] == "stored"


def test_raw_archive_refuses_a_different_file_with_the_same_name(tmp_path: Path) -> None:
    archive_export(_export(tmp_path, _posts()), tmp_path / "raw")
    changed = _export(tmp_path, _posts()[:1])
    with pytest.raises(SystemExit, match="different content"):
        archive_export(changed, tmp_path / "raw")


def test_dry_run_downloads_nothing(tmp_path: Path) -> None:
    export = _export(tmp_path, _posts())
    report = _run(
        tmp_path, export, lambda r: pytest.fail("no request in a dry run"), Clock(), dry_run=True
    )
    assert not (tmp_path / "data" / "manifests" / "images.jsonl").exists()
    text = format_report(report, dry_run=True)
    assert "images found: 3" in text and "Sticker 1" in text and "soonest 1.0 h" in text


def test_report_prints_counts_only(tmp_path: Path) -> None:
    export = _export(tmp_path, _posts())
    text = format_report(_run(tmp_path, export, _serve, Clock()), dry_run=False)
    for secret in ("fbcdn", "post-soon", "post-later", POST_TEXT, "synthetic", "oe="):
        assert secret not in text
    assert "outcomes: stored 3" in text
