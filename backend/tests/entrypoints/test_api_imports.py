"""The API's image installs no `ml` dependency group, and the API and the scheduler (#279) run in it: neither imports
any of it (issue #151 adds the forecasting router, which must stay light)."""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.slow
@pytest.mark.parametrize("process", ["api", "scheduler"])
def test_what_runs_in_the_api_image_imports_nothing_from_the_ml_group(process: str) -> None:
    # An import of numpy fails here, as in the image. (pyarrow does without it.)
    probe = (
        f"import sys; sys.modules['numpy'] = None; import horizon.entrypoints.{process}; "
        "heavy = ('polars', 'statsforecast', 'xlsxwriter', 'horizon.ml', "
        "'horizon.modules.forecasting.application.export_files', 'horizon.modules.forecasting.api'); "
        "print(sorted(m for m in sys.modules if m.startswith(heavy)))"
    )
    loaded = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)  # noqa: S603

    assert loaded.stdout.strip() == "[]"
