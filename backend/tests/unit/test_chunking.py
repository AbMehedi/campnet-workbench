"""``chunk_records`` (M2-04c). Pure: records are built by hand, sizes are made up."""

from collections.abc import Iterator

import pytest

from app.ingestion.chunking import MAX_CHUNK_BYTES, MAX_CHUNK_RECORDS, chunk_records
from app.ingestion.parsers import ParsedRecord


def _records(*sizes: int) -> list[ParsedRecord]:
    return [ParsedRecord(i, i + 1, {"n": i}, None, size) for i, size in enumerate(sizes)]


def _sizes(chunks: Iterator[list[ParsedRecord]]) -> list[list[int]]:
    return [[r.index for r in chunk] for chunk in chunks]


def test_defaults() -> None:
    assert (MAX_CHUNK_RECORDS, MAX_CHUNK_BYTES) == (500, 16 * 1024 * 1024)


def test_empty_input_gives_no_chunk() -> None:
    assert list(chunk_records([])) == []


def test_record_count_closes_a_chunk() -> None:
    assert _sizes(chunk_records(_records(*[1] * 7), max_records=3)) == [[0, 1, 2], [3, 4, 5], [6]]


def test_exact_multiple_has_no_empty_tail() -> None:
    assert _sizes(chunk_records(_records(*[1] * 6), max_records=3)) == [[0, 1, 2], [3, 4, 5]]


def test_byte_limit_closes_a_chunk_early() -> None:
    chunks = chunk_records(_records(4, 4, 4, 4, 4), max_bytes=10)
    assert _sizes(chunks) == [[0, 1], [2, 3], [4]]


def test_a_record_that_exactly_fills_the_limit_stays() -> None:
    assert _sizes(chunk_records(_records(4, 6, 1), max_bytes=10)) == [[0, 1], [2]]


def test_a_record_over_the_limit_gets_its_own_chunk() -> None:
    chunks = chunk_records(_records(2, 50, 2, 2), max_bytes=10)
    assert _sizes(chunks) == [[0], [1], [2, 3]]


def test_zero_sized_records_only_count_by_number() -> None:
    assert _sizes(chunk_records(_records(0, 0, 0, 0), max_records=3, max_bytes=1)) == [
        [0, 1, 2],
        [3],
    ]


def test_order_and_every_record_are_kept() -> None:
    records = _records(*[(i * 7) % 11 for i in range(200)])
    flat = [r for chunk in chunk_records(records, max_records=13, max_bytes=30) for r in chunk]
    assert flat == records


def test_it_is_lazy() -> None:
    def source() -> Iterator[ParsedRecord]:
        yield from _records(1, 1, 1)
        raise AssertionError("read past the first full chunk")

    chunks = chunk_records(source(), max_records=3)
    assert [r.index for r in next(chunks)] == [0, 1, 2]


@pytest.mark.parametrize("limits", [{"max_records": 0}, {"max_bytes": 0}, {"max_records": -1}])
def test_non_positive_limits_are_refused(limits: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="chunk limits must be positive"):
        list(chunk_records(_records(1), **limits))
