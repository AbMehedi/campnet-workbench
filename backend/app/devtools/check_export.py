"""Check a real Apify export without printing its content (M2-04g; ADR 0007).

    uv run python -m app.devtools.check_export ../var/real/<file>.json [--format json|jsonl]
        [--scraped-at 2026-12-10T09:00Z]

Runs the file through the import's parser and the ``apify.facebook_posts`` adapter and prints
counts and field names only: never text, names, IDs, URLs, hosts, dates, file paths or record
positions. Every printed name is allowlisted or identifier-shaped, at most 40 per section. No
database, no settings, no logging. An unexpected error prints its type only, never its message.
Exit codes: 0 report printed, 1 file error, 2 usage, 3 unexpected error.
Rules and reasons: docs/plans/M2-04g-real-export-check.md.
"""

import argparse
import ipaddress
import os
import re
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Final, NoReturn
from urllib.parse import parse_qs, urlsplit

from app.ingestion.adapters import get_adapter
from app.ingestion.adapters.apify_facebook_posts import (
    _ENGAGEMENT_KEYS,
    _METADATA_KEYS,
    _REACTION_COUNT,
    ADAPTER_ID,
    LATEST_EXCLUSIVE,
)
from app.ingestion.adapters.base import NormalizedRecord
from app.ingestion.issues import ImportFileError, Severity
from app.ingestion.parsers import count_jsonl_records, iter_records, validate_json_array
from app.models.imports import ImportFormat

MAX_NAMES: Final = 40
OTHER: Final = "<other>"
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,31}")
_INDEX = re.compile(r"\[[0-9]+\]")
_OE = re.compile(r"[0-9A-Fa-f]{1,16}")
_LATEST_OE: Final = int(LATEST_EXCLUSIVE.timestamp())

TYPENAMES: Final = frozenset({"Photo", "Video", "Album"})
HOSTS: Final = ("fbcdn.net", "fbsbx.com", "facebook.com")

# Keys the adapter reads, per place. A unit test fails if the adapter reads a key not listed.
KNOWN_TOP: Final = frozenset(
    {"postId", "text", "url", "time", "timestamp", "user", "media"}
    | set(_ENGAGEMENT_KEYS)
    | {source for _, source in _METADATA_KEYS}
)
KNOWN: Final[dict[str, frozenset[str]]] = {
    "user": frozenset({"id", "name"}),
    "media[]": frozenset({"__typename", "id", "photo_image", "thumbnail", "ocrText", "url"}),
    "media[].photo_image": frozenset({"uri", "width", "height"}),
}
PLACES: Final = ("top level", "user", "media[]", "media[].photo_image")


def is_known(place: str, key: str) -> bool:
    if place == "top level":
        return key in KNOWN_TOP or _REACTION_COUNT.fullmatch(key) is not None
    return key in KNOWN[place]


class Names:
    """Counts by name: identifier-shaped (or allowlisted) and at most MAX_NAMES; else OTHER."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()

    def key(self, name: object) -> str:
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            return OTHER
        if name in self.counts or len(self.counts.keys() - {OTHER}) < MAX_NAMES:
            return name
        return OTHER

    def add(self, name: object, n: int = 1) -> str:
        printed = self.key(name)
        self.counts[printed] += n
        return printed


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "array" if isinstance(value, list) else "object"


@dataclass
class Inventory:
    names: Names = field(default_factory=Names)
    types: dict[str, Counter[str]] = field(default_factory=dict)

    def add(self, obj: Mapping[str, object]) -> None:
        for key, value in obj.items():
            printed = self.names.add(key)
            self.types.setdefault(printed, Counter())[_json_type(value)] += 1


@dataclass
class Report:
    records: int = 0
    parser: Counter[str] = field(default_factory=Counter)
    accepted: int = 0
    rejected: int = 0
    with_warnings: int = 0
    issues: Counter[tuple[str, str, str]] = field(default_factory=Counter)
    first_hash: dict[str, str | None] = field(default_factory=dict)
    duplicates: int = 0
    changed: int = 0
    inventory: dict[str, Inventory] = field(
        default_factory=lambda: {p: Inventory() for p in PLACES}
    )
    per_post: Counter[str] = field(default_factory=Counter)
    typenames: Counter[str] = field(default_factory=Counter)
    refs: Counter[str] = field(default_factory=Counter)
    oe: Counter[str] = field(default_factory=Counter)
    from_ref: Counter[int] = field(default_factory=Counter)  # whole hours
    from_now: Counter[int] = field(default_factory=Counter)
    hosts: Counter[str] = field(default_factory=Counter)
    params: Names = field(default_factory=Names)


BUCKETS: Final = ("0", "1", "2", "3", "4-9", "10+")
REF_LINES: Final = ("refs", "with an ID", "with a URL", "with both dimensions")
MISSING: Final = "<missing>"


def _bucket(n: int) -> str:
    return str(n) if n <= 3 else "4-9" if n <= 9 else "10+"


def _host(hostname: str | None) -> str:
    if not hostname:
        return "<other-host>"
    try:
        ipaddress.ip_address(hostname)
        return "<ip>"
    except ValueError:
        pass
    host = hostname.lower()
    return next((d for d in HOSTS if host == d or host.endswith("." + d)), "<other-host>")


def oe_expiry(query: Mapping[str, list[str]]) -> int | None | str:
    """Unix seconds from a single valid ``oe``; ``None`` if absent; ``"bad"`` otherwise."""
    values = query.get("oe")
    if values is None:
        return None
    if len(values) != 1 or not _OE.fullmatch(values[0]):
        return "bad"
    seconds = int(values[0], 16)
    return seconds if seconds < _LATEST_OE else "bad"


def _add_url(report: Report, url: str, reference: datetime, now: datetime) -> None:
    parts = urlsplit(url)
    report.hosts[_host(parts.hostname)] += 1
    query = parse_qs(parts.query, keep_blank_values=True)
    for name in query:
        report.params.add(name)
    expiry = oe_expiry(query)
    if expiry is None:
        report.oe["without oe"] += 1
    elif expiry == "bad":
        report.oe["unparseable oe"] += 1
    else:
        assert isinstance(expiry, int)
        report.oe["with oe"] += 1
        report.from_ref[(expiry - int(reference.timestamp())) // 3600] += 1
        report.from_now[(expiry - int(now.timestamp())) // 3600] += 1


def _add_payload(report: Report, payload: Mapping[str, object]) -> None:
    report.inventory["top level"].add(payload)
    user = payload.get("user")
    if isinstance(user, Mapping):
        report.inventory["user"].add(user)
    media = payload.get("media")
    for item in media if isinstance(media, list) else ():
        if isinstance(item, Mapping):
            report.inventory["media[]"].add(item)
            image = item.get("photo_image")
            if isinstance(image, Mapping):
                report.inventory["media[].photo_image"].add(image)


def _add_record(
    report: Report,
    payload: Mapping[str, object],
    record: NormalizedRecord,
    reference: datetime,
    now: datetime,
) -> None:
    _add_payload(report, payload)
    for issue in record.issues:
        path = _INDEX.sub("[]", issue.field) if issue.field else "-"
        report.issues[(issue.severity.value, issue.code.value, path)] += 1
    if record.post is None:
        report.rejected += 1
        return
    report.accepted += 1
    if any(issue.severity is Severity.WARNING for issue in record.issues):
        report.with_warnings += 1
    assert record.source_record_id is not None
    if record.source_record_id in report.first_hash:
        report.duplicates += 1
        if report.first_hash[record.source_record_id] != record.content_sha256:
            report.changed += 1
    else:
        report.first_hash[record.source_record_id] = record.content_sha256
    report.per_post[_bucket(len(record.media))] += 1
    media = payload.get("media")
    for item in media if isinstance(media, list) else ():
        typename = item.get("__typename") if isinstance(item, Mapping) else None
        if typename is None:
            report.typenames[MISSING] += 1
        else:
            report.typenames[typename if typename in TYPENAMES else OTHER] += 1
    for ref in record.media:
        report.refs["refs"] += 1
        report.refs["with an ID"] += ref.source_media_id is not None
        report.refs["with both dimensions"] += (
            ref.declared_width is not None and ref.declared_height is not None
        )
        if ref.source_url is not None:
            report.refs["with a URL"] += 1
            _add_url(report, ref.source_url, reference, now)


def _hours(h: int) -> str:
    sign, h = ("-" if h < 0 else ""), abs(h)
    return f"{sign}{h // 24}d {h % 24}h" if h >= 24 else f"{sign}{h}h"


def _spread(hours: Counter[int]) -> str:
    ordered = sorted(hours.elements())
    if not ordered:
        return "none"
    expired = sum(n for h, n in hours.items() if h < 0)
    median = ordered[len(ordered) // 2]  # the upper middle value for an even count
    return (
        f"shortest {_hours(ordered[0])}, median {_hours(median)}, "
        f"longest {_hours(ordered[-1])}, expired {expired}"
    )


def _table(counts: Mapping[str, int], order: Sequence[str] = ()) -> list[str]:
    """Rows in ``order`` (zeros included) if given, else sorted by name; "none" if empty."""
    if order:
        return [f"  {name}: {counts.get(name, 0)}" for name in order]
    if not counts:
        return ["  none"]
    return [f"  {name}: {n}" for name, n in sorted(counts.items())]


def render(report: Report, fmt: ImportFormat, reference_label: str) -> str:
    lines = [
        "CampNet export check (aggregates only; skim before sharing)",
        f"file: format {fmt.value}, records {report.records}, lifetimes from {reference_label}",
        "parser rejections:",
        *_table(report.parser),
        f"adapter: accepted {report.accepted}, rejected {report.rejected}, "
        f"accepted with warnings {report.with_warnings}",
        "issues (severity code field count):",
        *([f"  {s} {c} {p} {n}" for (s, c, p), n in sorted(report.issues.items())] or ["  none"]),
        f"duplicates: {report.duplicates}, with different content {report.changed}",
        "fields (place key count types known):",
    ]
    for place in PLACES:
        inv = report.inventory[place]
        for name, n in sorted(inv.names.counts.items()):
            types = ",".join(sorted(inv.types[name]))
            known = "-" if name == OTHER else "known" if is_known(place, name) else "unknown"
            lines.append(f"  {place} {name} {n} {types} {known}")
    lines += [
        "images per accepted post:",
        *_table(report.per_post, BUCKETS),
        "media __typename (raw items of accepted posts, before the adapter skips any):",
        *_table(report.typenames),
        "media references:",
        *_table(report.refs, REF_LINES),
        "image links (the URL M2-08 would download):",
        *_table(report.oe),
        f"  lifetime from {reference_label}: {_spread(report.from_ref)}",
        f"  lifetime from now: {_spread(report.from_now)}",
        "link hosts:",
        *_table(report.hosts),
        "link query parameters:",
        *_table(report.params.counts),
    ]
    return "\n".join(lines) + "\n"


def check(stream: BinaryIO, fmt: ImportFormat, reference: datetime, now: datetime) -> Report:
    """Raises ``ImportFileError`` for a file an import would refuse as a whole."""
    if fmt is ImportFormat.JSON:
        validate_json_array(stream)
    else:
        count_jsonl_records(stream)
    stream.seek(0)
    adapter = get_adapter(ADAPTER_ID)
    report = Report()
    for parsed in iter_records(stream, fmt):
        report.records += 1
        if parsed.issue is not None or parsed.payload is None:
            report.parser[parsed.issue.code.value if parsed.issue else OTHER] += 1
            continue
        _add_record(report, parsed.payload, adapter.normalize(parsed.payload), reference, now)
    return report


def _scraped_at(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError(
            "use ISO 8601 with an offset, e.g. 2026-12-10T09:00Z"
        ) from None
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("needs an offset or Z, e.g. 2026-12-10T09:00Z")
    return parsed.astimezone(UTC)


class _Parser(argparse.ArgumentParser):
    """argparse repeats what was typed (paths, values); a file name can be sensitive too."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print("campnet: invalid arguments; see --help", file=sys.stderr)
        raise SystemExit(2)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m app.devtools.check_export",
        description="Check an Apify export; prints counts and field names only (ADR 0007).",
        allow_abbrev=False,
    )
    parser.add_argument("file", type=Path)
    parser.add_argument("--format", choices=[f.value for f in ImportFormat])
    parser.add_argument("--scraped-at", type=_scraped_at, metavar="TIME")
    return parser


def _format(parser: argparse.ArgumentParser, args: argparse.Namespace) -> ImportFormat:
    if args.format:
        return ImportFormat(args.format)
    suffix = args.file.suffix.lower()
    if suffix in (".json", ".jsonl"):
        return ImportFormat(suffix[1:])
    parser.error("cannot tell the format from the file extension; add --format json|jsonl")


def main(argv: Sequence[str] | None = None, *, now: datetime | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        fmt = _format(parser, args)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        try:
            stream = args.file.open("rb")
            mtime = os.fstat(stream.fileno()).st_mtime
        except OSError:
            print("campnet: cannot read the file", file=sys.stderr)
            return 1
        with stream:
            reference = args.scraped_at or datetime.fromtimestamp(mtime, UTC)
            label = "--scraped-at" if args.scraped_at else "file mtime"
            try:
                report = check(stream, fmt, reference, now or datetime.now(UTC))
            except ImportFileError as exc:
                print(f"file error: {exc.code.value}", file=sys.stderr)
                return 1
        sys.stdout.write(render(report, fmt, label))
        return 0
    except Exception as exc:  # noqa: BLE001 - the type only: a message could hold real content
        print(f"campnet: unexpected error: {type(exc).__name__}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
