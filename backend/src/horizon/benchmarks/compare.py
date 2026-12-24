"""Compare two results of the same dataset, typically the base and head commits of a change.

Flags follow the release gate of testing-strategy §5: WAPE or pinball loss worse by more than 1 %
relative, or 80 % interval coverage outside 75–85 %. The scores of the intermittent and lumpy series
(`intermittent_*`) are gated like those of all series. Enforcing the gate is not done here; this reports.

The coverage of what a run would publish (`run --chosen`) is judged by demand class, lag and level of groups of series
too (`outside_band`), except on the CI sample, whose classes have too few series: there only the whole is.
"""

from __future__ import annotations

from dataclasses import dataclass

from horizon.benchmarks.results import INTERMITTENT_PREFIX, Coverage, Result

REGRESSION_LIMIT = 0.01  # relative
GATED = ("wape", "pinball")  # lower is better
COVERAGE_BAND = (0.75, 0.85)
MIN_PERIODS = 200  # fewer scored periods say too little about a class or a lag to judge it
ONLY_THE_WHOLE = ("synthetic-tiny",)


@dataclass(frozen=True, slots=True)
class Change:
    model: str
    metric: str
    base: float | None
    head: float | None
    relative: float | None  # (head - base) / |base|
    flagged: bool
    reason: str


def is_judged(result: Result, level: Coverage) -> bool:
    """Whether the coverage of a level of groups says something: with few periods it does not."""
    return result.dataset not in ONLY_THE_WHOLE and level.periods >= MIN_PERIODS


def outside_band(result: Result) -> list[Coverage]:
    """The scopes of the chosen forecast that are judged and whose coverage is outside the band."""
    judged = [
        scope
        for scope in result.chosen_coverage
        if scope.scope == "all" or (result.dataset not in ONLY_THE_WHOLE and scope.periods >= MIN_PERIODS)
    ]
    judged += [level for level in result.level_coverage if is_judged(result, level)]
    return [scope for scope in judged if scope.share is None or not COVERAGE_BAND[0] <= scope.share <= COVERAGE_BAND[1]]


def compare(base: Result, head: Result) -> list[Change]:
    if (base.dataset, base.dataset_sha256, base.entry_sha256) != (head.dataset, head.dataset_sha256, head.entry_sha256):
        raise ValueError(
            f"results are on different data ({base.dataset} {base.dataset_sha256[:12]} vs "
            f"{head.dataset} {head.dataset_sha256[:12]}, or a different split); compare runs of the same dataset"
        )
    changes: list[Change] = []
    for model in sorted(set(base.models) & set(head.models)):
        before, after = base.models[model].metrics, head.models[model].metrics
        for metric in sorted(set(before) & set(after)):
            b, h = before[metric], after[metric]
            relative = (h - b) / abs(b) if b is not None and h is not None and b != 0 else None
            reason = ""
            gated = metric.removeprefix(INTERMITTENT_PREFIX)  # the breakout is gated like the whole
            if gated in GATED and relative is not None and relative > REGRESSION_LIMIT:
                reason = f"regression over {REGRESSION_LIMIT:.0%}"
            elif gated in GATED and b == 0 and h is not None and h > 0:
                reason = "regression from zero"
            elif gated == "coverage_80" and h is not None and not COVERAGE_BAND[0] <= h <= COVERAGE_BAND[1]:
                reason = f"outside {COVERAGE_BAND[0]:.0%}-{COVERAGE_BAND[1]:.0%}"
            changes.append(Change(model, metric, b, h, relative, bool(reason), reason))
    return changes
