"""What a manifest outside the lake records about a Parquet file. Apart from `horizon.core.lake`, which reads and
writes the files, so that domain code can name one without importing the object store."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class LakeFile:
    """One listed file, with what it must still be when it is read."""

    key: str
    rows: int
    bytes: int
    sha256: str
