"""The real-export check prints aggregates only (M2-04g; ADR 0007). Synthetic data only."""

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.devtools import check_export
from app.ingestion.adapters import get_adapter
from app.ingestion.parsers import MAX_RECORDS_PER_IMPORT
from tests.support.apify_records import DROP, MIXED_TEXT, _photo, _record
from tests.support.fixtures import EDGE_CASES, SMALL_JSON, SMALL_JSONL, open_fixture

BACKEND_DIR = Path(__file__).parents[2]
REF = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
NOW = REF + timedelta(hours=1)
S = "Zq7sentinel"  # every sentinel contains this


def _write(path: Path, records: list[Any]) -> Path:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), "utf-8")
    os.utime(path, (REF.timestamp(), REF.timestamp()))
    return path


def _run(capsys: pytest.CaptureFixture[str], *argv: str | Path) -> tuple[int, str, str]:
    code = check_export.main([str(a) for a in argv], now=NOW)
    out, err = capsys.readouterr()
    return code, out, err


def _cdn(oe: str | None, host: str = "scontent.xx-1.fna.fbcdn.net", extra: str = "") -> str:
    query = f"oh=abc{extra}" + (f"&oe={oe}" if oe is not None else "")
    return f"https://{host}/v/t39/photo.jpg?{query}"


def _post(n: int, *uris: str, **overrides: Any) -> dict[str, Any]:
    media = [
        _photo(i, id=f"91{n:06d}{i:08d}", photo_image={"uri": u, "width": 9, "height": 9})
        for i, u in enumerate(uris)
    ]
    return _record(**({"postId": f"90{n:014d}", "media": media} | overrides))


def _hex(dt: datetime) -> str:
    return format(int(dt.timestamp()), "x")


# --- The main guarantee: nothing but counts and names -------------------------------------------


def _leaky_records() -> list[dict[str, Any]]:
    # Identifier-shaped keys and parameter names are printed by design (decision 4), so the
    # sentinels here sit in values, in names that aren't identifier-shaped, or past the caps.
    many_keys = {f"k{i:02d}": i for i in range(41)}  # one more than the cap
    photo = _photo(
        0,
        id=f"{S}-media-id",
        photo_image={"uri": _cdn("7fffffff", host=f"{S}-sub.fbcdn.net", extra=f"&{S}-p={S}v")},
        url=f"https://www.example.com/{S}-permalink",
        ocrText=f"{S} alt text",
    )
    other_host = _photo(1, id="9100000000000002", photo_image={"uri": f"https://{S}.example.org/a"})
    bad_thumbnail = _photo(2, id="9100000000000003", photo_image={}, thumbnail=f"no url {S}")
    odd_type = {"__typename": f"{S}Type", "id": f"{S}-odd"}
    return [
        _record(
            postId=f"{S}-post",
            text=f"{MIXED_TEXT} {S}-text",
            url=f"https://www.example.com/{S}-url",
            pageName=f"{S} page",
            user={"id": f"{S}-user", "name": f"{S} name"},
            media=[photo, other_host, bad_thumbnail, odd_type],
            **{f"{S} key with spaces": f"{S}-v1", f"{S}_identifier_but_too_long_key": 1},
            **many_keys,
            link=f"https://{S}-link.example.net/",
        ),
        _record(postId=None, media=[_photo(0, id=f"{S}-rejected")]),
    ]


def test_no_value_ever_reaches_stdout_or_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path / f"{S}-name.jsonl", _leaky_records())
    with path.open("a", encoding="utf-8") as f:  # records the parser rejects, with content
        f.write('{"text": "' + S + ' broken json"\n')
        f.write('["' + S + ' not an object"]\n')
        f.write('{"postId": "9000000000000777", "text": "' + S + '\\u0000nul"}\n')
    code, out, err = _run(capsys, path)
    assert code == 0
    for stream in (out, err):
        assert S not in stream
        assert "Zq7" not in stream
        assert MIXED_TEXT[:5] not in stream
    assert "  invalid_json: 1" in out and "  not_an_object: 1" in out
    assert "  unsupported_null_character: 1" in out
    assert "<other>" in out and "<other-host>" in out
    assert "warning invalid_url media[].thumbnail 1" in out
    assert "warning unsupported_media_type media[].__typename 1" in out
    top = [line for line in out.splitlines() if line.startswith("  top level ")]
    assert len({line.split()[2] for line in top} - {"<other>"}) == check_export.MAX_NAMES


def test_an_unexpected_error_prints_its_type_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Broken:
        def normalize(self, _payload: Mapping[str, object]) -> None:
            raise ValueError(f"{S} post text")

    monkeypatch.setattr(check_export, "get_adapter", lambda _id: Broken())
    code, out, err = _run(capsys, _write(tmp_path / "a.jsonl", [_post(1)]))
    assert (code, out) == (3, "")
    assert err == "campnet: unexpected error: ValueError\n"


# --- Reading and file errors ---------------------------------------------------------------------


def _fixture_copy(tmp_path: Path, name: str) -> Path:
    with open_fixture(name) as stream:
        path = tmp_path / Path(name).name
        path.write_bytes(stream.read())
    return path


def test_json_and_jsonl_give_the_same_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reports = []
    for name in (SMALL_JSON, SMALL_JSONL):
        code, out, _ = _run(
            capsys, _fixture_copy(tmp_path, name), "--scraped-at", "2024-05-01T00:00Z"
        )
        assert code == 0
        reports.append(out.replace("format jsonl", "format json"))
    assert reports[0] == reports[1]
    assert "adapter: accepted 6, rejected 0" in reports[0]


def test_edge_cases_match_the_import_expectations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(capsys, _fixture_copy(tmp_path, EDGE_CASES))
    assert code == 0
    assert "records 11" in out
    for line in (
        "  invalid_json: 1",
        "  not_an_object: 1",
        "  error missing_field postId 1",
        "  warning naive_timestamp time 2",
        "duplicates: 1, with different content 1",
    ):
        assert line in out


@pytest.mark.parametrize(
    ("name", "content", "code"),
    [
        ("empty.json", b"", "INVALID_JSON"),
        ("object.json", b'{"postId": "1"}', "NOT_A_JSON_ARRAY"),
        ("many.jsonl", b"{}\n" * (MAX_RECORDS_PER_IMPORT + 1), "TOO_MANY_RECORDS"),
    ],
)
def test_file_errors_print_the_code_and_exit_1(
    name: str,
    content: bytes,
    code: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / name).write_bytes(content)
    assert _run(capsys, tmp_path / name) == (1, "", f"file error: {code}\n")


def test_a_missing_file_prints_a_fixed_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, tmp_path / f"{S}.jsonl")
    assert (code, out, err) == (1, "", "campnet: cannot read the file\n")


@pytest.mark.parametrize(
    "argv",
    [
        [f"{S}.txt"],
        [f"{S}.jsonl", "--scraped-at", f"{S}"],
        [f"{S}.jsonl", "--scraped-at", "2026-12-10T09:00"],
        [f"{S}.jsonl", "--format", f"{S}"],
        [f"{S}.jsonl", f"{S}-extra words"],
    ],
)
def test_usage_errors_exit_2_without_echoing_input(
    argv: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, *[str(tmp_path / argv[0]), *argv[1:]])
    assert (code, out) == (2, "")
    assert err.endswith("campnet: invalid arguments; see --help\n") and S not in err


def test_format_option_overrides_the_extension(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path / "export.txt", [_post(1)])
    code, out, _ = _run(capsys, path, "--format", "jsonl")
    assert code == 0 and "format jsonl, records 1" in out


# --- Link lifetimes -------------------------------------------------------------------------------


def test_lifetimes_and_unparseable_oe(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    uris = [
        _cdn(_hex(REF + timedelta(hours=2))),
        _cdn(_hex(REF + timedelta(days=3))),
        _cdn(_hex(REF + timedelta(days=10))),
        _cdn(_hex(REF - timedelta(hours=5))),
        _cdn(None),
        _cdn("zz"),
        _cdn("ffffffffffffffff"),
        _cdn(_hex(REF), extra=f"&oe={_hex(REF)}"),
    ]
    path = _write(tmp_path / "a.jsonl", [_post(i, u) for i, u in enumerate(uris)])
    code, out, _ = _run(capsys, path)
    assert code == 0
    assert "lifetimes from file mtime" in out
    assert "  unparseable oe: 3\n  with oe: 4\n  without oe: 1\n" in out
    assert "lifetime from file mtime: shortest -5h, median 3d 0h, longest 10d 0h, expired 1" in out
    assert "lifetime from now: shortest -6h, median 2d 23h, longest 9d 23h, expired 1" in out
    assert "  fbcdn.net: 8" in out


def test_scraped_at_overrides_the_file_time(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path / "a.jsonl", [_post(1, _cdn(_hex(REF + timedelta(days=1))))])
    _, out, _ = _run(capsys, path, "--scraped-at", "2026-12-09T09:00Z")
    assert "lifetime from --scraped-at: shortest 2d 0h" in out


@pytest.mark.parametrize(
    ("host", "bucket"),
    [
        ("scontent.xx-1.fna.fbcdn.net", "fbcdn.net"),
        ("FBCDN.NET", "fbcdn.net"),
        ("127.0.0.1", "<ip>"),
        ("cdn.example.org", "<other-host>"),
        ("fbcdn.net.example.org", "<other-host>"),
    ],
)
def test_hosts_are_bucketed(host: str, bucket: str) -> None:
    assert check_export._host(host) == bucket


# --- Records -------------------------------------------------------------------------------------


def test_duplicates_count_same_and_changed_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = [_post(1), _post(1), _post(1, text="changed"), _post(2)]
    _, out, _ = _run(capsys, _write(tmp_path / "a.jsonl", records))
    assert "duplicates: 2, with different content 1" in out


def test_a_rejected_record_adds_no_media(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rejected = _post(1, _cdn("7fffffff"), postId=DROP)
    _, out, _ = _run(capsys, _write(tmp_path / "a.jsonl", [rejected]))
    assert "adapter: accepted 0, rejected 1" in out
    assert "media references:\n  refs: 0\n" in out
    assert "before the adapter skips any):\n  none" in out


class _Recorder(dict[str, Any]):
    """A payload that records which keys the adapter reads, at every level."""

    def __init__(self, place: str, data: Mapping[str, Any], seen: set[tuple[str, str]]) -> None:
        super().__init__(data)
        self.place, self.seen = place, seen

    def get(self, key: str, default: Any = None) -> Any:
        self.seen.add((self.place, key))
        return super().get(key, default)

    def __getitem__(self, key: str) -> Any:
        self.seen.add((self.place, key))
        return super().__getitem__(key)

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str):
            self.seen.add((self.place, key))
        return super().__contains__(key)

    # .items()/.keys() are not recorded: they read every key, which says nothing about which
    # keys the adapter depends on.


def test_every_key_the_adapter_reads_is_known() -> None:
    seen: set[tuple[str, str]] = set()
    record = _post(1, _cdn("7fffffff"))
    media = [
        _Recorder(
            "media[]",
            m | {"photo_image": _Recorder("media[].photo_image", m["photo_image"], seen)},
            seen,
        )
        for m in record["media"]
    ]
    payload = _Recorder(
        "top level",
        record | {"user": _Recorder("user", record["user"], seen), "media": media},
        seen,
    )
    get_adapter("apify.facebook_posts").normalize(payload)
    assert seen
    assert [(p, k) for p, k in sorted(seen) if not check_export.is_known(p, k)] == []
    assert check_export.is_known("top level", "reactionWowCount")
    assert not check_export.is_known("top level", "feedbackId")


def test_the_module_imports_without_settings_or_a_database() -> None:
    # No APP_*/DATABASE*/REDIS* variables. It runs in backend/, which has no .env (that lives at
    # the repo root), so no settings file is found either.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("APP_", "DATABASE", "REDIS"))}
    code = "import app.devtools.check_export"
    result = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", code], cwd=BACKEND_DIR, env=env, check=False, capture_output=True
    )
    assert result.returncode == 0, result.stderr


def test_the_report_body(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    many_params = "".join(f"&p{i:02d}=1" for i in range(41))
    video = {"__typename": "Video", "id": "9100000000000901"}
    album = {"__typename": "Album", "id": "9100000000000902"}
    untyped = {"id": "9100000000000903"}
    no_size = _photo(9, id="9100000000000904", photo_image={"uri": _cdn("7fffffff")})
    many_user_keys = {f"u{i:02d}": 1 for i in range(41)}
    records = [
        _post(1),
        _post(2, _cdn("7fffffff", extra=many_params)),
        _post(3, _cdn("7fffffff"), _cdn("7ffffffe"), _cdn("7ffffffd"), _cdn("7ffffffc")),
        _record(postId="9000000000000004", media=[video, album, untyped, no_size]),
        _record(
            postId="9000000000000005",
            media=[],
            user={"id": "9000000000000099"} | many_user_keys,
        ),
    ]
    code, out, _ = _run(capsys, _write(tmp_path / "a.jsonl", records))
    assert code == 0
    assert "images per accepted post:\n  0: 2\n  1: 2\n  2: 0\n  3: 0\n  4-9: 1\n  10+: 0\n" in out
    for line in ("  Album: 1", "  Photo: 6", "  Video: 1", "  <missing>: 1"):
        assert line in out
    expected_refs = (
        "media references:\n  refs: 6\n  with an ID: 6\n  with a URL: 6\n"
        "  with both dimensions: 5\n"
    )
    assert expected_refs in out
    assert "  top level feedbackId 5 string unknown" in out
    assert "  top level postId 5 string known" in out
    user_rows = [line for line in out.splitlines() if line.startswith("  user ")]
    assert len({line.split()[1] for line in user_rows} - {"<other>"}) == check_export.MAX_NAMES
    params = out.split("link query parameters:\n")[1].splitlines()
    assert len([p for p in params if not p.startswith("  <other>")]) == check_export.MAX_NAMES
