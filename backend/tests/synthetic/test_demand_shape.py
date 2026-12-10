from collections import Counter

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

# Syntetos–Boylan thresholds (04-forecasting-engine §3).
ADI_CUT, CV2_CUT = 1.32, 0.49


def _classify(demand: np.ndarray) -> str:
    nonzero = demand[demand > 0]
    if nonzero.size < 2:
        return "lumpy"
    adi = demand.size / nonzero.size
    cv2 = float((nonzero.std() / nonzero.mean()) ** 2)
    if adi < ADI_CUT:
        return "smooth" if cv2 < CV2_CUT else "erratic"
    return "intermittent" if cv2 < CV2_CUT else "lumpy"


def test_all_four_demand_classes_present(truth: pa.Table) -> None:
    active = truth.filter(pc.not_equal(truth["truth_state"], "inactive"))
    series = active.group_by(["item_code", "location_code", "customer_code", "channel_code"]).aggregate(
        [("true_demand", "list")]
    )
    classes = Counter(_classify(np.asarray(values)) for values in series["true_demand_list"].to_pylist())
    assert set(classes) == {"smooth", "erratic", "intermittent", "lumpy"}
    assert min(classes.values()) >= 0.05 * series.num_rows, classes


def test_stockout_periods_lower_recorded_sales(truth: pa.Table) -> None:
    censored = truth.filter(pc.equal(truth["truth_state"], "censored"))
    assert censored.num_rows
    recorded = np.asarray(censored["recorded_quantity"])
    true = np.asarray(censored["true_demand"])
    assert (recorded <= true).all()
    assert recorded.sum() < 0.7 * true.sum()


def test_promotions_lift_demand(truth: pa.Table) -> None:
    active = truth.filter(pc.not_equal(truth["truth_state"], "inactive"))
    promoted = np.asarray(active.filter(active["promotion"])["true_demand"]).mean()
    regular = np.asarray(active.filter(pc.invert(active["promotion"]))["true_demand"]).mean()
    assert promoted > regular
