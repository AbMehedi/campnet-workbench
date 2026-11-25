"""Paths to the committed synthetic Apify export files (M2-04d; AGENTS.md rule 1)."""

from pathlib import Path
from typing import BinaryIO

FIXTURES = Path(__file__).parent.parent / "fixtures" / "apify"
SMALL_JSON = "facebook_posts_small.json"
SMALL_JSONL = "facebook_posts_small.jsonl"
EDGE_CASES = "facebook_posts_edge_cases.jsonl"


def open_fixture(name: str) -> BinaryIO:
    return (FIXTURES / name).open("rb")
