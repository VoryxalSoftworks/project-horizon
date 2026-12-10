"""Synthetic demand data for local development, CI, benchmarks and load tests.

Deterministic: the same profile and seed give byte-identical files on any machine with the same
library versions. The generator reads no input, uses no network and never touches real data.
Production code never imports this package; tests, benchmarks and `make seed` do.

    uv run --project backend python -m horizon.synthetic --profile tiny --out data/synthetic
"""

from horizon.synthetic.output import owned_files, write_dataset
from horizon.synthetic.profiles import MAX_SERIES, MAX_YEARS, PROFILES, Profile, resolve

__all__ = ["MAX_SERIES", "MAX_YEARS", "PROFILES", "Profile", "owned_files", "resolve", "write_dataset"]
