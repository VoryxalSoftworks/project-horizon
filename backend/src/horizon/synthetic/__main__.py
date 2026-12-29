"""Command line: `python -m horizon.synthetic --help`."""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from horizon.synthetic.output import write_dataset
from horizon.synthetic.profiles import MAX_SERIES, MAX_YEARS, PROFILES, resolve


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m horizon.synthetic", description="Write a deterministic synthetic demand dataset."
    )
    parser.add_argument(
        "--profile",
        choices=sorted(PROFILES),
        default="default",
        help="size preset: tiny (200 series, 2 years), sample (500, 3), default (20 000, 3), large (200 000, 3)",
    )
    parser.add_argument("--out", type=Path, default=Path("data/synthetic"), help="output directory")
    parser.add_argument("--seed", type=int, help="random seed (default 42)")
    parser.add_argument("--series", type=int, help=f"number of series, at most {MAX_SERIES}")
    parser.add_argument("--years", type=int, help=f"years of history, at most {MAX_YEARS}")
    parser.add_argument("--bucket", choices=["week", "month"], help="time bucket (default week)")
    parser.add_argument(
        "--until",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="the Monday where the history ends; the last period is the one before (default 2026-11-30)",
    )
    parser.add_argument("--chunk-size", type=int, help="series per chunk; changes memory use, not the output")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace the generated files in a non-empty directory (other files are kept)",
    )
    args = parser.parse_args(argv)

    try:
        profile = resolve(
            args.profile,
            series=args.series,
            years=args.years,
            bucket=args.bucket,
            seed=args.seed,
            chunk_size=args.chunk_size,
            until=args.until,
        )
        started = time.perf_counter()
        manifest = write_dataset(profile, args.out, overwrite=args.overwrite)
    except (ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    rows = manifest["rows"]
    assert isinstance(rows, dict)
    print(
        f"{profile.series} series x {manifest['periods']} {profile.bucket}s, "
        f"{rows['canonical/demand_history']} demand rows, written to {args.out.resolve()} "
        f"in {time.perf_counter() - started:.1f} s"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
