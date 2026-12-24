"""A benchmark result: the metrics of every model on one dataset, and what produced them.

Stored as JSON at `<data-dir>/results/<dataset>/<commit>.json` (`-dirty` when the working tree had
changes), so results of different commits sit side by side and `compare` can diff any two. Provenance
follows 04-forecasting-engine §14: commit, lockfile hash, dataset and manifest-entry hashes, seed, host.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

FORMAT_VERSION = 1
INTERMITTENT_PREFIX = "intermittent_"  # the metrics of the intermittent and lumpy series


@dataclass(frozen=True, slots=True)
class Split:
    test_start: str
    horizon: int
    season_length: int
    series: int
    train_periods: int
    intermittent_series: int | None = None  # intermittent or lumpy in the training window; None before it was kept


@dataclass(frozen=True, slots=True)
class ModelResult:
    metrics: dict[str, float | None]
    seconds: float  # fit and forecast, wall clock


@dataclass(frozen=True, slots=True)
class Coverage:
    """How often the test window's demand is between the lowest and the highest quantile of the chosen forecast."""

    scope: str  # "all", a demand class, "unclassified", a lag such as "lag 3", or a level such as "item"
    periods: int
    share: float | None


@dataclass(frozen=True, slots=True)
class Result:
    format_version: int
    dataset: str
    dataset_sha256: str
    entry_sha256: str
    seed: int | None
    commit: str  # git SHA, or "unknown" outside a repository
    dirty: bool
    uv_lock_sha256: str | None
    created_at: str
    host: dict[str, str | int]
    split: Split
    quantiles: tuple[float, ...]
    models: dict[str, ModelResult]
    chosen_coverage: tuple[Coverage, ...] = ()  # when the choice of a run was scored too (`--chosen`)
    level_coverage: tuple[Coverage, ...] = ()  # then also of groups of series, by level; a period of a group is one

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Result:
        if raw.get("format_version") != FORMAT_VERSION:
            raise ValueError(f"result format_version must be {FORMAT_VERSION}, got {raw.get('format_version')!r}")
        return cls(
            **{
                **raw,
                "split": Split(**raw["split"]),
                "quantiles": tuple(raw["quantiles"]),
                "chosen_coverage": tuple(Coverage(**scope) for scope in raw.get("chosen_coverage", ())),
                "level_coverage": tuple(Coverage(**scope) for scope in raw.get("level_coverage", ())),
                "models": {name: ModelResult(**model) for name, model in raw["models"].items()},
            }
        )

    @classmethod
    def read(cls, path: Path) -> Result:
        try:
            return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            raise ValueError(f"{path} is not a benchmark result: {error}") from error

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
