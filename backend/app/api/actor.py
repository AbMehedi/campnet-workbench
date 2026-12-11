"""Who is calling. Before authentication (M4-01/02) every caller is the same anonymous dev actor.

The ingestion routes exist only in development and test (ADR 0006 §6). Every route that will
need a user depends on ``get_current_actor``: the single place M4-02 replaces.
"""

import uuid
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class Actor:
    user_id: uuid.UUID | None
    kind: Literal["dev-anonymous"]


def get_current_actor() -> Actor:
    return Actor(user_id=None, kind="dev-anonymous")
