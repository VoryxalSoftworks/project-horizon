"""Public interface of the forecasting module, the only file other modules may import.

`profile_series` classifies the series of a demand snapshot and corrects their outliers and stockouts for one
forecast run (issue #24). The run itself, which gives the run id and calls it from a workflow, is #101.

It needs the `ml` dependency group, which the API's image does not have.
"""

from horizon.ml.cleansing import CleansingSettings
from horizon.modules.forecasting.application.profiling import (
    CORRECTIONS_SCHEMA,
    PROFILES_SCHEMA,
    ProfilingInputs,
    profile_series,
    read_corrections,
    read_profiles,
)
from horizon.modules.forecasting.domain.errors import ForecastingError, RunInputsChanged

__all__ = [
    "CORRECTIONS_SCHEMA",
    "PROFILES_SCHEMA",
    "CleansingSettings",
    "ForecastingError",
    "ProfilingInputs",
    "RunInputsChanged",
    "profile_series",
    "read_corrections",
    "read_profiles",
]
