"""Demand classification by ADI and CV² (Syntetos-Boylan; 04-forecasting-engine §3)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from horizon.ml.metrics import Matrix
from horizon.ml.panel import OBSERVED, Panel, States, blocks

ADI_LIMIT = 1.32
CV2_LIMIT = 0.49
MIN_PERIODS = 4  # with fewer recorded periods a series is new (04 §3): too few to tell

SMOOTH, ERRATIC, INTERMITTENT, LUMPY, NO_DEMAND, SHORT_HISTORY = range(6)
CLASSES = ("smooth", "erratic", "intermittent", "lumpy")  # by code
UNCLASSIFIED = {NO_DEMAND: "no_demand", SHORT_HISTORY: "short_history"}  # why a series has no class


@dataclass(frozen=True, slots=True)
class Classification:
    """One value per series. ADI and CV² are NaN for a series with no demand."""

    code: npt.NDArray[np.int8]
    adi: npt.NDArray[np.float64]
    cv2: npt.NDArray[np.float64]


def classify(panel: Panel) -> Classification:
    """From the recorded demand, before any correction. A period that is missing or limited by a stockout says
    nothing about demand, so it counts neither as a period nor as one without demand. A period whose returns
    exceed its sales has no demand."""
    parts = [_classify(panel.quantity[block], panel.state[block]) for block in blocks(panel)]
    return Classification(
        np.concatenate([part.code for part in parts]),
        np.concatenate([part.adi for part in parts]),
        np.concatenate([part.cv2 for part in parts]),
    )


def _classify(quantity: Matrix, state: States) -> Classification:
    observed = (state == OBSERVED) & np.isfinite(quantity)
    demand: Matrix = np.where(observed & (quantity > 0), quantity, 0.0)
    periods = observed.sum(axis=1)
    with_demand = (demand > 0).sum(axis=1)
    none = with_demand == 0
    count = np.where(none, 1, with_demand)
    scale = np.where(none, 1.0, demand.max(axis=1, initial=0.0))  # so that the squares of large quantities are finite
    scaled = demand / scale[:, None]
    mean = scaled.sum(axis=1) / count
    variance = np.where(demand > 0, (scaled - mean[:, None]) ** 2, 0.0).sum(axis=1) / count
    adi = np.where(none, np.nan, periods / count)
    cv2 = np.where(none, np.nan, variance / np.where(none, 1.0, mean) ** 2)
    code = np.where(adi < ADI_LIMIT, SMOOTH, INTERMITTENT) + (cv2 >= CV2_LIMIT)
    code = np.where(periods < MIN_PERIODS, SHORT_HISTORY, np.where(none, NO_DEMAND, code))
    return Classification(code.astype(np.int8), adi, cv2)
