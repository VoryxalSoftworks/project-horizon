"""Writing a dataset: streaming writers, the owned file list and the manifest.

Large tables are written chunk by chunk, so memory stays bounded at any size. Parquet row groups have
a fixed number of rows and CSV is row-based, so the bytes do not depend on the chunk size.
`manifest.json` is written last: a directory without it holds an incomplete dataset.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from types import TracebackType

import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from horizon import __version__
from horizon.synthetic import canonical, erp_export
from horizon.synthetic.demand import Block, block_count, generate_block
from horizon.synthetic.hierarchies import MasterData, build_master_data
from horizon.synthetic.periods import Calendar, build_calendar
from horizon.synthetic.profiles import RNG_BLOCK, Profile

FORMAT_VERSION = 1
ROW_GROUP_ROWS = 262_144
MANIFEST = "manifest.json"
CANONICAL_MASTER = ("items", "locations", "customers", "channels", "hierarchy_levels", "hierarchy_nodes")
ERP_MASTER = ("SB1", "SM0", "SA1")


def owned_files() -> tuple[str, ...]:
    """Every path the generator writes, relative to the output directory. Nothing else is touched."""
    canonical_files = [
        f"canonical/{name}.{ext}" for name in (*CANONICAL_MASTER, "demand_history") for ext in ("csv", "parquet")
    ]
    erp_files = [f"erp/{name}.csv" for name in (*ERP_MASTER, "SD2")]
    return (*canonical_files, *erp_files, "truth/truth.parquet", MANIFEST)


def prepare_output(out_dir: Path, *, overwrite: bool) -> Path:
    """Resolve the output directory; refuse a non-empty one unless overwrite, then remove only owned files."""
    out_dir = out_dir.resolve()
    if out_dir.exists() and not out_dir.is_dir():
        raise NotADirectoryError(f"{out_dir} exists and is not a directory")
    if out_dir.exists() and any(out_dir.iterdir()):
        if not overwrite:
            raise FileExistsError(f"{out_dir} is not empty; pass --overwrite to replace the generated files")
        for relative in owned_files():
            (out_dir / relative).unlink(missing_ok=True)
    for sub in ("canonical", "erp", "truth"):
        (out_dir / sub).mkdir(parents=True, exist_ok=True)
    return out_dir


class _Sink:
    """One table written to Parquet and/or CSV as chunks arrive."""

    def __init__(self, schema: pa.Schema, parquet: Path | None, csv: Path | None) -> None:
        self.rows = 0
        self._buffer: list[pa.Table] = []
        self._buffered = 0
        self._parquet = pq.ParquetWriter(parquet, schema, compression="zstd") if parquet else None
        self._csv = pacsv.CSVWriter(csv, schema) if csv else None

    def write(self, table: pa.Table) -> None:
        self.rows += table.num_rows
        if self._csv:
            self._csv.write_table(table)
        if self._parquet:
            self._buffer.append(table)
            self._buffered += table.num_rows
            while self._buffered >= ROW_GROUP_ROWS:
                self._flush(ROW_GROUP_ROWS)

    def _flush(self, rows: int) -> None:
        assert self._parquet is not None
        pending = pa.concat_tables(self._buffer)
        self._parquet.write_table(pending.slice(0, rows), row_group_size=ROW_GROUP_ROWS)
        rest = pending.slice(rows)
        self._buffer = [rest] if rest.num_rows else []
        self._buffered = rest.num_rows

    def close(self) -> None:
        if self._parquet:
            if self._buffered:
                self._flush(self._buffered)
            self._parquet.close()
        if self._csv:
            self._csv.close()

    def __enter__(self) -> _Sink:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self.close()


def _blocks(profile: Profile, master: MasterData, calendar: Calendar) -> Iterator[Block]:
    """Blocks in series order, grouped in chunks of chunk_size series (the unit to parallelise later)."""
    per_chunk = profile.chunk_size // RNG_BLOCK
    total = block_count(profile.series)
    for chunk_start in range(0, total, per_chunk):
        for block in range(chunk_start, min(chunk_start + per_chunk, total)):
            yield generate_block(block, profile, master, calendar)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for piece in iter(lambda: handle.read(1 << 20), b""):
            digest.update(piece)
    return digest.hexdigest()


def write_dataset(profile: Profile, out_dir: Path, *, overwrite: bool = False) -> dict[str, object]:
    """Generate the dataset for a profile into out_dir and return its manifest."""
    profile = profile.validated()
    out_dir = prepare_output(out_dir, overwrite=overwrite)
    calendar = build_calendar(profile.bucket, profile.years)
    master = build_master_data(profile.series, len(calendar.starts), profile.seed)
    counts: dict[str, int] = {}

    for name, table in canonical.master_tables(master, calendar).items():
        pq.write_table(table, out_dir / f"canonical/{name}.parquet", compression="zstd")
        pacsv.write_csv(table, out_dir / f"canonical/{name}.csv")
        counts[f"canonical/{name}"] = table.num_rows
    for name, table in erp_export.master_tables(master).items():
        pacsv.write_csv(table, out_dir / f"erp/{name}.csv")
        counts[f"erp/{name}"] = table.num_rows

    with (
        _Sink(
            canonical.DEMAND_SCHEMA,
            out_dir / "canonical/demand_history.parquet",
            out_dir / "canonical/demand_history.csv",
        ) as demand,
        _Sink(erp_export.SALES_SCHEMA, None, out_dir / "erp/SD2.csv") as sales,
        _Sink(erp_export.TRUTH_SCHEMA, out_dir / "truth/truth.parquet", None) as truth,
    ):
        for block in _blocks(profile, master, calendar):
            demand.write(canonical.demand_table(block, master, calendar))
            sales.write(erp_export.sales_table(block, master, calendar))
            truth.write(erp_export.truth_table(block, master, calendar))
    counts["canonical/demand_history"] = demand.rows
    counts["erp/SD2"] = sales.rows
    counts["truth/truth"] = truth.rows

    files = {
        relative: {"bytes": (out_dir / relative).stat().st_size, "sha256": _sha256(out_dir / relative)}
        for relative in owned_files()
        if relative != MANIFEST
    }
    settings = asdict(profile)
    del settings["chunk_size"]  # does not change the output
    manifest: dict[str, object] = {
        "generator": "horizon.synthetic",
        "generator_version": __version__,
        "format_version": FORMAT_VERSION,
        "profile": settings,
        "series": profile.series,
        "periods": len(calendar.starts),
        "first_period": calendar.starts[0].isoformat(),
        "last_period": calendar.starts[-1].isoformat(),
        "grain": {"keys": list(canonical.GRAIN), "bucket": profile.bucket},
        "rows": counts,
        "files": files,
    }
    (out_dir / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest
