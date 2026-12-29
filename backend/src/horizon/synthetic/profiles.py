"""Generator settings: named size profiles, overrides and their limits."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import Literal, get_args

Bucket = Literal["week", "month"]

MAX_SERIES = 200_000
MAX_YEARS = 10
# Series draw their randomness in fixed blocks of this size. Writer chunks hold whole blocks, so the
# chunk size never changes the output and blocks can be generated in parallel.
RNG_BLOCK = 256
DEFAULT_CHUNK = 16 * RNG_BLOCK
DEFAULT_SEED = 42
MAX_SEED = 2**64 - 1  # seeds are folded into 64-bit counter-based draws


@dataclass(frozen=True, slots=True)
class Profile:
    """What to generate. Same profile and seed always give byte-identical files."""

    name: str
    series: int
    years: int
    bucket: Bucket = "week"
    seed: int = DEFAULT_SEED
    chunk_size: int = DEFAULT_CHUNK
    until: date | None = None  # the Monday where the history ends; None: the fixed `periods.ANCHOR`

    def validated(self) -> Profile:
        """Return self, or raise ValueError listing every setting out of bounds."""
        errors: list[str] = []
        if not 1 <= self.series <= MAX_SERIES:
            errors.append(f"series must be between 1 and {MAX_SERIES}, got {self.series}")
        if not 1 <= self.years <= MAX_YEARS:
            errors.append(f"years must be between 1 and {MAX_YEARS}, got {self.years}")
        if self.bucket not in get_args(Bucket):
            errors.append(f"bucket must be week or month, got {self.bucket!r}")
        if not 0 <= self.seed <= MAX_SEED:
            errors.append(f"seed must be between 0 and 2**64 - 1, got {self.seed}")
        if self.chunk_size <= 0 or self.chunk_size % RNG_BLOCK:
            errors.append(f"chunk size must be a positive multiple of {RNG_BLOCK}, got {self.chunk_size}")
        if self.until is not None and self.until.weekday() != 0:
            errors.append(f"until must be a Monday, got {self.until}")
        if errors:
            raise ValueError("; ".join(errors))
        return self


PROFILES: dict[str, Profile] = {
    "tiny": Profile("tiny", series=200, years=2),
    "sample": Profile("sample", series=500, years=3),  # what a trial tenant starts with (horizon.modules.trials)
    "default": Profile("default", series=20_000, years=3),
    "large": Profile("large", series=MAX_SERIES, years=3),
}


def resolve(
    name: str = "default",
    *,
    series: int | None = None,
    years: int | None = None,
    bucket: str | None = None,
    seed: int | None = None,
    chunk_size: int | None = None,
    until: date | None = None,
) -> Profile:
    """A named profile with optional overrides, validated."""
    if name not in PROFILES:
        raise ValueError(f"unknown profile {name!r}; choose one of {', '.join(PROFILES)}")
    profile = PROFILES[name]
    if series is not None:
        profile = replace(profile, series=series)
    if years is not None:
        profile = replace(profile, years=years)
    if bucket is not None:
        profile = replace(profile, bucket=bucket)  # type: ignore[arg-type]  # checked by validated()
    if seed is not None:
        profile = replace(profile, seed=seed)
    if chunk_size is not None:
        profile = replace(profile, chunk_size=chunk_size)
    if until is not None:
        profile = replace(profile, until=until)
    return profile.validated()
