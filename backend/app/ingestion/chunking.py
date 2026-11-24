"""Group parsed records into chunks that are committed together (M2-04c).

Pure and lazy: it holds at most one chunk. A chunk is bounded by record count and by payload
bytes, so a file of large records can't make one transaction (and its memory) arbitrarily big.
"""

from collections.abc import Iterable, Iterator

from app.ingestion.parsers import ParsedRecord

MAX_CHUNK_RECORDS = 500
MAX_CHUNK_BYTES = 16 << 20  # 16 MiB


def chunk_records(
    records: Iterable[ParsedRecord],
    *,
    max_records: int = MAX_CHUNK_RECORDS,
    max_bytes: int = MAX_CHUNK_BYTES,
) -> Iterator[list[ParsedRecord]]:
    """Yield non-empty lists in input order.

    A chunk closes at ``max_records`` records, or before a record that would take it past
    ``max_bytes``. A record larger than ``max_bytes`` gets a chunk of its own.
    """
    if max_records < 1 or max_bytes < 1:
        raise ValueError("chunk limits must be positive")
    chunk: list[ParsedRecord] = []
    size = 0
    for record in records:
        if chunk and size + record.byte_size > max_bytes:
            yield chunk
            chunk, size = [], 0
        chunk.append(record)
        size += record.byte_size
        if len(chunk) == max_records:
            yield chunk
            chunk, size = [], 0
    if chunk:
        yield chunk
