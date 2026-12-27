"""The check of a large table in pieces makes the report that the check of the whole table makes, on random data with
nulls, duplicates, gaps and every other defect."""

from __future__ import annotations

import random
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from horizon.core.canonical.contracts import CONTRACTS, DatasetContract, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.core.lake import PART_ROWS, TableManifest, TablePart
from horizon.modules.ingestion.domain import quality
from horizon.modules.ingestion.domain.history import BatchProfile
from horizon.modules.ingestion.domain.quality import PiecewiseAssessment, QualityReport, Severity, assess
from horizon.modules.ingestion.domain.snapshots import Window
from horizon.modules.ingestion.domain.uploads import MAX_ROWS
from horizon.modules.ingestion.infrastructure import pieces
from horizon.modules.ingestion.infrastructure.pieces import ROW, Spill, is_large, piece_count, pieces_by_key

DEMAND, INVENTORY = CONTRACTS["demand_history"], CONTRACTS["inventory_snapshot"]
MONDAY = date(2025, 1, 6)
TODAY = date(2026, 1, 1)
GRAINS = {
    "demand_history": Grain(frozenset({"item_code", "location_code"}), "week"),
    "inventory_snapshot": Grain(frozenset({"item_code", "location_code"}), "week"),
}


def random_rows(rng: random.Random, contract: DatasetContract, defects: float) -> list[dict[str, Any]]:
    """Weeks of a few series, with gaps. Each defect touches a row with the probability `defects`."""
    assert contract.fact is not None
    demand = contract is DEMAND
    rows: list[dict[str, Any]] = []
    for item in range(rng.randint(1, 12)):
        for place in range(rng.randint(1, 3)):
            for week in rng.sample(range(45), rng.randint(1, 45)):
                row: dict[str, Any] = {
                    contract.fact.period: MONDAY + timedelta(weeks=week),
                    "item_code": f"I{item}",
                    "location_code": f"L{place}",
                }
                amount = float(rng.choice([0, 1, 5, -2, 1000]))
                if demand:
                    state = rng.choice(["observed", "observed", "censored", "missing"])
                    row |= {"observation_state": state, "quantity": None if state == "missing" else amount}
                else:
                    row |= {"on_hand": amount, "blocked": rng.choice([None, 1.0])}
                rows.append(row)
    spoil: list[dict[str, Any]] = [
        {"item_code": None},
        {"item_code": " padded "},
        {"item_code": "x" * 65},
        {"location_code": None},
        {"location_code": "unknown"},
        {contract.fact.period: MONDAY + timedelta(days=2)},
        {contract.fact.period: TODAY + timedelta(weeks=9, days=-3)},
        *(
            [{"quantity": float("nan")}, {"quantity": None}, {"observation_state": "?"}, {"channel_code": "WEB"}]
            if demand
            else [{"on_hand": float("inf")}, {"allocated": float("nan")}]
        ),
    ]
    for row in list(rows):
        if rng.random() < defects:
            row |= rng.choice(spoil)
        if rng.random() < defects:
            rows.append(dict(row))
    rng.shuffle(rows)
    return rows


def in_pieces(  # noqa: PLR0913 - what `assess` takes, and how to cut
    rng: random.Random,
    directory: Path,
    table: pa.Table,
    contract: DatasetContract,
    count: int,
    known: dict[str, pa.StringArray] | None,
    earlier: Sequence[BatchProfile],
    window: Window | None = None,
) -> QualityReport:
    grain = GRAINS[contract.name]
    assert contract.fact is not None
    keys = [key for key in contract.fact.keys if key in grain.keys]
    spill = Spill(directory)
    numbered = table.append_column(ROW, pa.array(range(table.num_rows), pa.int64()))
    while numbered.num_rows:
        part = numbered.slice(0, rng.randint(1, 200))
        numbered = numbered.slice(part.num_rows)
        spill.add(pieces_by_key(part, keys, count), part)
    assessment = PiecewiseAssessment(contract, grain, today=TODAY, known_codes=known, window=window)
    for piece in spill.pieces:
        rows = spill.take(piece)
        assessment.add(rows.drop_columns([ROW]), rows.column(ROW).combine_chunks())
    assert not list(directory.iterdir())
    return assessment.finish(earlier)


@pytest.mark.parametrize("count", [1, 16])
@pytest.mark.parametrize("dataset", ["demand_history", "inventory_snapshot"])
@pytest.mark.parametrize("seed", range(12))
def test_a_report_in_pieces_is_the_same_report(
    seed: int, dataset: str, count: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(quality, "MAX_SERIES", 5)
    rng = random.Random(seed)  # noqa: S311 - test data
    contract = CONTRACTS[dataset]
    defects = rng.choice([0.0, 0.0, 0.01, 0.2])
    table = pa.Table.from_pylist(random_rows(rng, contract, defects), schema=arrow_schema(contract))
    known = {"item_code": pa.array([f"I{n}" for n in range(9)]), "location_code": pa.array(["L0", "L1"])}
    before = [
        BatchProfile(rows, MONDAY, MONDAY + timedelta(weeks=20), {MONDAY + timedelta(weeks=n): 10.0 for n in range(20)})
        for rows in (10_000, 20_000)
    ]
    earlier = rng.choice([[], before])

    window = rng.choice([None, Window(MONDAY + timedelta(weeks=3), MONDAY + timedelta(weeks=40))])

    whole = assess(table, contract, GRAINS[dataset], today=TODAY, known_codes=known, earlier=earlier, window=window)
    split = in_pieces(rng, tmp_path, table, contract, count, known, earlier, window)

    assert split == whole
    assert (split.profile and split.profile.first_rows) == (whole.profile and whole.profile.first_rows)
    if defects == 0.0:
        assert whole.profile is not None, "the comparison reaches the counts of the series"


def test_a_row_outside_the_declared_window_blocks_the_batch() -> None:
    row = {"item_code": "A", "location_code": "1", "quantity": 1.0, "observation_state": "observed"}
    rows = [{**row, "period_start": MONDAY + timedelta(weeks=n)} for n in range(4)]
    table = pa.Table.from_pylist(rows, schema=arrow_schema(DEMAND))

    def found(first: int, last: int) -> list[tuple[str, Severity, int, tuple[int, ...]]]:
        window = Window(MONDAY + timedelta(weeks=first), MONDAY + timedelta(weeks=last))
        report = assess(table, DEMAND, GRAINS["demand_history"], today=TODAY, window=window)
        return [(f.rule, f.severity, f.count, f.first_rows) for f in report.findings if f.rule == "outside_window"]

    assert found(0, 3) == found(-2, 9) == []
    assert found(1, 2) == [("outside_window", Severity.BLOCKING, 2, (0, 3))]


def test_a_piece_too_large_to_check_blocks_the_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pieces, "MAX_PIECE_ROWS", 5)
    rows = [
        {
            "period_start": MONDAY,
            "item_code": "A",
            "location_code": "1",
            "quantity": 1.0,
            "observation_state": "observed",
        }
    ] * 6
    table = pa.Table.from_pylist(rows, schema=arrow_schema(DEMAND))
    spill = Spill(tmp_path)
    spill.add(pieces_by_key(table, ["item_code"], 8), table)
    (piece,) = spill.pieces
    assert spill.is_too_large(piece)

    assessment = PiecewiseAssessment(DEMAND, GRAINS["demand_history"], today=TODAY)
    assessment.refuse(spill.rows(piece))
    report = assessment.finish()

    assert report.blocked and report.rows == 6 and report.totals is None
    assert [(f.rule, f.severity, f.count) for f in report.findings] == [("series_too_long", Severity.BLOCKING, 6)]


def test_which_tables_are_large() -> None:
    def manifest(rows: int, parts: int) -> TableManifest:
        return TableManifest(rows, tuple(TablePart(f"p{n}", 1, None) for n in range(parts)))

    assert not is_large(manifest(MAX_ROWS, MAX_ROWS // PART_ROWS))
    assert is_large(manifest(MAX_ROWS + 1, 3))
    assert is_large(manifest(1_000, 3))  # few rows, of long texts
    assert piece_count(manifest(1_000, 1)) == 1
    assert piece_count(manifest(10_000_000, 10)) == 32
    assert piece_count(manifest(600_000_000, 600)) == 1024
