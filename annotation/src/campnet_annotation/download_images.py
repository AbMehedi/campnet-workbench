"""Download every image of an Apify export into ``var/annotation/images/`` (ANN-2, ADR 0008).

Run it on the day of the scrape: signed image links expire about 4½ days after it.

    uv run campnet-download-images <export.json|.jsonl> [--dry-run]

What it does:

1. Copies the export into ``raw/`` once, read-only. It refuses a different file with the same
   name, so the raw archive is write-once.
2. Finds every image each post showed, skipping images already stored by an earlier run.
3. Fetches soonest-expiring links first, under ADR 0008. An expired link is never fetched.
4. Stores each image as ``images/<sha256>.<ext>``, the bytes exactly as received, read-only.
5. Appends one line per image to ``manifests/images.jsonl``. That file is append-only, and it is
   the only place that says which post an image belongs to.

It prints counts only: no URLs, IDs or text (ADR 0007).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from campnet_annotation import __version__
from campnet_annotation.apify_media import ExtractStats, ImageRef, extract_images, iter_records
from campnet_annotation.fetch import (
    CheckedImage,
    FetchError,
    Resolver,
    fetch_image,
    make_client,
    oe_expiry,
    system_resolver,
)

DEFAULT_DATA_DIR = Path(__file__).resolve().parents[3] / "var" / "annotation"
MANIFEST_SCHEMA = 1
MAX_ATTEMPTS = 3
EXTENSIONS = {"jpeg": "jpg", "png": "png", "webp": "webp", "gif": "gif"}


@dataclass
class RunReport:
    stats: ExtractStats
    already_stored: int = 0
    outcomes: Counter[str] = field(default_factory=Counter)  # stored / failed / skipped
    reasons: Counter[str] = field(default_factory=Counter)  # failure and skip codes
    formats: Counter[str] = field(default_factory=Counter)
    new_files: int = 0
    bytes_stored: int = 0
    expiry_hours: list[float] = field(default_factory=list)


def archive_export(export: Path, raw_dir: Path) -> tuple[Path, str]:
    """Copy the export into ``raw/`` once and return (archived path, SHA-256)."""
    digest = _sha256_file(export)
    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / export.name
    if export.resolve() == target.resolve():
        return target, digest
    if target.exists():
        if _sha256_file(target) != digest:
            raise SystemExit(
                f"raw/{target.name} already exists with different content. "
                "Rename the new export (e.g. add the scrape date) and run again."
            )
        return target, digest
    shutil.copy2(export, target)
    target.chmod(0o444)
    return target, digest


def stored_keys(manifest: Path) -> set[tuple[str, int, str]]:
    keys: set[tuple[str, int, str]] = set()
    if not manifest.exists():
        return keys
    with manifest.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # a line cut off by an interrupted run; the image is simply retried
            if record.get("outcome") == "stored":
                keys.add((record["post_id"], record["media_index"], record["source_field"]))
    return keys


def order_by_expiry(refs: list[ImageRef]) -> list[tuple[ImageRef, int | None]]:
    """Soonest ``oe`` expiry first; links without one go last (ADR 0008 §3)."""
    with_expiry = [(ref, oe_expiry(ref.url)) for ref in refs]
    return sorted(with_expiry, key=lambda pair: (pair[1] is None, pair[1] or 0))


def store_image(image: CheckedImage, images_dir: Path) -> tuple[str, str, bool]:
    """Write ``<sha256>.<ext>`` once; return (sha256, file name, newly written)."""
    digest = hashlib.sha256(image.data).hexdigest()
    name = f"{digest}.{EXTENSIONS[image.format]}"
    target = images_dir / name
    if target.exists():
        return digest, name, False
    temporary = images_dir / f".{name}.{uuid.uuid4().hex}.part"
    with temporary.open("xb") as handle:
        handle.write(image.data)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.chmod(0o444)
    temporary.replace(target)
    return digest, name, True


def download(
    export: Path,
    data_dir: Path,
    *,
    client: httpx.Client,
    resolver: Resolver,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    dry_run: bool = False,
) -> RunReport:
    archived, export_sha = archive_export(export, data_dir / "raw")
    images_dir = data_dir / "images"
    manifest = data_dir / "manifests" / "images.jsonl"
    images_dir.mkdir(parents=True, exist_ok=True)
    manifest.parent.mkdir(parents=True, exist_ok=True)

    stats = ExtractStats()
    refs = extract_images(iter_records(archived), stats)
    report = RunReport(stats)
    with _lock(manifest.parent / ".lock"):
        done = stored_keys(manifest)
        todo = [ref for ref in refs if ref.key not in done]
        report.already_stored = len(refs) - len(todo)
        ordered = order_by_expiry(todo)
        start = now()
        report.expiry_hours = [(oe - start) / 3600 for _, oe in ordered if oe is not None]
        if dry_run:
            return report
        run_id = uuid.uuid4().hex
        with manifest.open("a", encoding="utf-8") as out:
            for ref, oe in ordered:
                record = _attempt(ref, oe, client, resolver, images_dir, now, sleep, report)
                record.update(
                    schema=MANIFEST_SCHEMA,
                    tool_version=__version__,
                    run_id=run_id,
                    export_file=archived.name,
                    export_sha256=export_sha,
                )
                out.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                out.flush()
    return report


def _attempt(
    ref: ImageRef,
    oe: int | None,
    client: httpx.Client,
    resolver: Resolver,
    images_dir: Path,
    now: Callable[[], float],
    sleep: Callable[[float], None],
    report: RunReport,
) -> dict[str, object]:
    record: dict[str, object] = {
        "post_id": ref.post_id,
        "media_index": ref.media_index,
        "media_id": ref.media_id,
        "typename": ref.typename,
        "kind": ref.kind,
        "source_field": ref.source_field,
        "declared_width": ref.declared_width,
        "declared_height": ref.declared_height,
        "link_expires_at": _iso(oe) if oe is not None else None,
        "attempted_at": _iso(now()),
    }
    attempts = 0
    outcome, reason = "failed", "unknown"
    while True:
        if oe is not None and now() >= oe:
            outcome, reason = ("skipped" if attempts == 0 else "failed"), "link_expired"
            break
        attempts += 1
        try:
            image = fetch_image(client, ref.url, resolver)
        except FetchError as error:
            reason = error.code
            if not error.retryable or attempts >= MAX_ATTEMPTS:
                break
            sleep(min(error.retry_after or 2.0**attempts, 60.0))
            continue
        digest, name, new = store_image(image, images_dir)
        record.update(
            sha256=digest,
            file=name,
            format=image.format,
            bytes=len(image.data),
            width=image.width,
            height=image.height,
        )
        report.formats[image.format] += 1
        if new:
            report.new_files += 1
            report.bytes_stored += len(image.data)
        outcome, reason = "stored", ""
        break
    report.outcomes[outcome] += 1
    if reason:
        report.reasons[reason] += 1
    record.update(
        outcome=outcome, reason=reason or None, attempts=attempts, finished_at=_iso(now())
    )
    return record


def format_report(report: RunReport, *, dry_run: bool) -> str:
    s = report.stats
    lines = [
        f"posts: {s.posts} (without postId: {s.posts_without_id}, "
        f"unparseable lines: {s.unparseable_lines})",
        f"media items: {s.media_items}; images found: {sum(s.images.values())} "
        f"({_counts(s.images)})",
        "media __typename (GraphQL type names): " + _counts(s.typenames),
        "media without a usable image, by __typename: " + _counts(s.no_image),
        f"already stored by an earlier run: {report.already_stored}",
    ]
    hours = report.expiry_hours
    if hours:
        lines.append(
            f"link expiry from now: soonest {min(hours):.1f} h, latest {max(hours):.1f} h; "
            f"already expired: {sum(1 for h in hours if h <= 0)}"
        )
    if dry_run:
        lines.append("dry run: nothing was downloaded")
        return "\n".join(lines)
    lines += [
        "outcomes: " + _counts(report.outcomes),
        "reasons: " + _counts(report.reasons),
        "formats: " + _counts(report.formats),
        f"new image files: {report.new_files} ({report.bytes_stored / 1_048_576:.1f} MiB)",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="campnet-download-images",
        description="Download the images of an Apify export (prints counts only).",
    )
    parser.add_argument("export", type=Path, help="Apify export (.json array or .jsonl)")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--dry-run", action="store_true", help="count only, download nothing")
    args = parser.parse_args(argv)
    if not args.export.is_file():
        parser.error("the export file does not exist")
    with make_client() as client:
        report = download(
            args.export,
            args.data_dir,
            client=client,
            resolver=system_resolver,
            dry_run=args.dry_run,
        )
    print(format_report(report, dry_run=args.dry_run))
    return 0 if report.outcomes.get("failed", 0) == 0 else 1


@contextmanager
def _lock(path: Path) -> Iterator[None]:
    with path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another download run is in progress") from None
        yield


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


def _counts(counter: Counter[str]) -> str:
    return ", ".join(f"{key} {value}" for key, value in counter.most_common()) or "none"


if __name__ == "__main__":
    sys.exit(main())
