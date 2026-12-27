"""The periods that a batch covers. Apart from `snapshots`, which needs pyarrow: the repository's own checks read what
ingestion names without it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True, slots=True)
class Window:
    """The periods a batch covers, both ends included."""

    first: date
    last: date
