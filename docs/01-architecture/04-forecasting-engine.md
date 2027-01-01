# 04 · Forecasting Engine

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-24 |
| **Owners** | ML team |
| **Related** | [ADR-0007](../02-adr/0007-ray-for-distributed-ml.md) · [ADR-0008](../02-adr/0008-forecasting-model-strategy.md) · [Planning engine](05-planning-engine.md) · [Testing strategy §5](../03-engineering/testing-strategy.md#5-ml-evaluation-gates) |

The forecasting engine turns a tenant's curated history into a **probabilistic, backtested, explainable** statistical forecast for every series, every week, at low cost. It is the heart of the product and the main source of our competitive advantage.

---

## 1. Design goals

| Goal | Concretely |
|---|---|
| **Accuracy you can verify** | Every series has a backtest score; every champion beats or matches a naive benchmark, or we fall back to the benchmark and say so |
| **Probabilistic** | Quantile forecasts (default p10, p25, p50, p75, p90), calibrated, so inventory and risk can use them |
| **Robust over clever** | A model zoo that wins on *typical* B2B demand: short, noisy, seasonal and intermittent. Deep learning is a candidate, not the default |
| **Scales linearly and cheaply** | 100 k series end to end in < 60 min; < US$ 5 of compute per 100 k series per run on spot instances |
| **Reproducible** | Same snapshot + config + code version ⇒ same forecast (seeded, versions pinned in the run manifest) |
| **Explainable** | For each series: demand class, model, main drivers, decomposition (level / trend / seasonality / events) |

## 2. Pipeline

```mermaid
flowchart TB
    A["1 · Load snapshot<br/>(curated history, master data,<br/>events, drivers)"] --> B["2 · Aggregate to forecast level<br/>& bucket"]
    B --> C["3 · Profile & classify<br/>ADI / CV², ABC / XYZ,<br/>history length, lifecycle"]
    C --> D["4 · Cleanse<br/>outliers, stockout censoring,<br/>structural breaks, succession"]
    D --> E["5 · Feature build<br/>calendar, events, lags,<br/>rolling stats, drivers"]
    E --> F["6 · Backtest candidates<br/>rolling-origin CV"]
    F --> G["7 · Select & ensemble<br/>per series / per class"]
    G --> H["8 · Final fit & forecast<br/>quantiles"]
    H --> I["9 · Reconcile hierarchy<br/>(Phase 2)"]
    I --> J["10 · Calibrate intervals<br/>(conformal)"]
    J --> K["11 · Post-process<br/>lifecycle, constraints, rounding"]
    K --> L["12 · Publish<br/>S3 outputs, ClickHouse,<br/>run report"]
```

Each numbered step is a **Temporal activity** in the `ForecastRunWorkflow`. Heavy steps (4 to 10) run as Ray tasks over **series partitions** (shards of ~2,000 to 10,000 series). Global models (LightGBM, neural) are trained once per tenant and class, then used to predict across partitions.

## 3. Profiling and demand classification

Every series is profiled before modelling. Profiles route series to the right candidate models and drive the UI's exception views.

| Profile | Rule | Routes to |
|---|---|---|
| **Smooth** | ADI < 1.32 and CV² < 0.49 | ETS, ARIMA, Theta, LightGBM global, foundation model |
| **Erratic** | ADI < 1.32 and CV² ≥ 0.49 | ETS (damped), LightGBM global, foundation model, quantile-heavy ensembles |
| **Intermittent** | ADI ≥ 1.32 and CV² < 0.49 | Croston (SBA), TSB, ADIDA, IMAPA, LightGBM (Tweedie) |
| **Lumpy** | ADI ≥ 1.32 and CV² ≥ 0.49 | TSB, ADIDA, LightGBM (Tweedie), empirical bootstrap for quantiles |
| **Short history** (< 2 seasonal cycles) | length check | Foundation model (zero-shot), hierarchy top-down, similarity (P2) |
| **New / no history** | launch date in future or < 4 periods | New-product introduction module (P2): attribute similarity + launch curves |
| **Dormant / phasing out** | no demand for N periods or end-of-life flag | Zero or decay forecast; flagged to the planner |

ADI = average inter-demand interval; CV² = squared coefficient of variation of non-zero demand (Syntetos–Boylan classification). ABC is by value share; XYZ is by forecastability (CV of de-seasonalised demand).

How the class is computed (`horizon.ml.classification`):

- **From the recorded demand, before cleansing.** The class describes what happened, and cleansing needs the class. One very large outlier can therefore make a steady series erratic.
- **Only observed periods count.** A missing period, or one limited by a stockout, counts neither as a period nor as one without demand. ADI is observed periods divided by periods with demand.
- **Only complete periods count:** the last N periods that had ended by the run's as-of date.
- **No class without evidence.** A series with no demand (`no_demand`) or with fewer than 4 observed periods (`short_history`) has no class, and its profile gives the reason.

The run stores one row per series in `profiles/` ([data platform §3](02-data-platform.md#3-lake-layout)): its keys, class, ADI, CV², first and last period, and the counts of observed, censored, missing and corrected periods. ABC and XYZ are of the item-location, not of the series: they are a table of their own, `segments` ([inventory §5](06-inventory-optimization.md#5-service-level-optimization)). The profiles for short history in seasonal cycles and dormant series are not computed yet.

## 4. Cleansing

Cleansing changes the **training target**, never the stored history. Both raw and cleansed values are kept (`qty` and `qty_cleansed`) so planners can see and override every correction. Each corrected period is one row of the run's `corrections/`, with the recorded and corrected quantities, the reason, the expected demand, the limit, the version of the method and, for a stockout, whether the tenant's file marked it or inventory found it. The training target is the recorded demand with those rows applied, so leaving a row out undoes it.

| Issue | Method |
|---|---|
| **Outliers** | Robust decomposition by medians (§4.1); residuals beyond k × MAD are flagged and capped at the threshold, never removed. A peak that a known event explains is kept, and the run's results name the event (§4.1, step 6). |
| **Stockouts (censored demand)** | The periods that the tenant's file marks are censored. So is an observed period with no stock on hand and sales below its expected demand, when the run is given an inventory snapshot (§4.2). The target is the expected demand (§4.1), never less than what was sold. Global models can exclude the period from the loss instead. |
| **Structural breaks** | Change-point detection (PELT on level) flags breaks; history before a confirmed break is down-weighted or truncated. Planners can confirm or reject breaks. |
| **Succession** | Histories of predecessor items are joined to successors with a scaling factor ([domain model §4](01-domain-model.md#4-series-identity-and-dimensions)). |
| **Calendar effects** | Monthly buckets are adjusted for working days when the tenant enables it (Brazil has large holiday variation month to month). |

**No look-ahead in backtests.** Cleansing and imputation are fitted again at every backtest origin, using only the data available at that origin: outlier thresholds, stockout imputations and break detection never see the periods being evaluated. Otherwise the backtest would credit the model with knowledge it could not have had on the forecast date.

### 4.1 Expected demand

Outliers and stockouts both need the demand that a period would normally have (`horizon.ml.cleansing`):

1. Work on the **square root** of demand. Its spread grows with its size, and on the plain scale the ordinary peaks of an erratic series would be capped, about 9 % of its volume.
2. **Smooth and erratic series:** a centred running median, plus the median of the same season over the years once the series spans two of them. A peak that returns every year is then mostly expected, not an outlier. The season is measured around a running median over a whole season (53 weeks, 13 months; 29 days for daily series), read only where the window is at least 90 % as full as the fullest one of the series: a shorter or emptier window keeps part of the season, which a long gap would then be filled with. Over a gap as long as the window, such as a long stockout, the median is on a line between the levels around it, or stays at the last one. **Intermittent and lumpy series:** the median of their own non-zero demand.
3. **Outlier limit:** expected ± k × MAD (k = 4 by default). The spread is at least 12.5 % of the expected root, so with the default nothing between 25 % and 225 % of the expected demand is capped. Zeros and returns are never outliers, and a series with fewer than 8 periods with demand is not checked.
4. **A new level is not an outlier.** Three or more periods with demand in a row beyond the limit, on one side, are kept. Medians cannot follow a new level in the latest periods yet, and those matter most to a forecast. One or two such periods at the end of the history cannot be told from an error and are capped until a third one arrives.
5. **Stockout estimate:** the expected demand, scaled so that over the observed periods it adds up to the demand.
6. **A peak a known event explains is kept** ([#231](https://github.com/VoryxalSoftworks/project-horizon/issues/231); `respect_events`, on by default, §13). A period is explained for a series when its location has, in that period, a holiday of any kind, a commercial date, or days of a tenant event of kind `holiday`, `promotion` or `campaign` (the run's calendar features, §5.1, `horizon.ml.calendar.explained`).
   - A high outlier in an explained period is not capped. It is a row of `corrections` with the reason `event`, its recorded quantity as the corrected one, and `event` naming what explains it (`promotion, black_friday`). The training target keeps the peak, and `profiles` counts it (`event_peaks`).
   - Low outliers are capped whatever the calendar says, and `closure` and `other` events explain no peak.
   - Only events known at the run's as-of date count, as in the calendar table. The backtest's origins and the forecast read the same table, so an origin keeps the same peaks.

Medians were chosen over STL because they ignore the outliers they are used to find, accept gaps, and run on all series at once: 100,000 weekly series with five years of history take about 35 s and 1 GB on one process, from loaded files to results. On synthetic data more than 95 % of the outliers planted in smooth series are found, less than 2 % of ordinary periods are capped in every class, and stockout estimates add up to within 10 % of the true demand. Erratic and lumpy series are the weak point: only about 3 to 6 in 10 planted outliers stand out from their ordinary demand.

### 4.2 Stockouts found from inventory

A run may be given an inventory snapshot as well as the demand one (`horizon.ml.stockouts`). Its balances find the stockouts that the tenant's file does not mark:

- **Matching.** When the grain has a location, a series uses its item's stock at that location. Otherwise the item is out of stock only when no location had any: a negative balance does not hide another location's stock, and a location with no balance that day counts as empty.
- **Periods.** A balance belongs to the period that contains its date. A period with any balance at zero or below had no stock.
- **Between two empty balances.** Balances may be rarer than the demand periods, such as monthly stock for weekly demand. The periods between two consecutive balances that both say there was no stock had none either, when every one of them has a recorded demand of exactly zero. The reason: a delivery that nobody bought from would still be there at the second balance. A sale proves that a delivery came, and nobody knows which periods it lasted, so any sale leaves all the periods between the two balances as recorded, those with zeros too. So does a return, which brings goods back, or a missing period, which may hide a sale. A balance with stock ends the stretch, also when it is in the same period as an empty one: the balance nearest to the gap counts. Nothing is filled before the first empty balance or after the last, and the distance between the two does not matter.
- **Rule.** An observed period with no stock that sold less than its expected demand (§4.1, step 5) is censored; the comparison is strict. That expected demand, and the class it depends on, come from the other periods, those not known to be without stock: with the zeros of a long stockout in it, it would fall to zero and hide the stockout. A series with fewer than 4 such periods has nothing to compare with, and nothing is marked in it. The series is then classified and cleansed with the periods found, so the zeros of a stockout no longer make a steady item look intermittent. Missing periods are never marked, a series with no balances is left as recorded, and nothing is marked when stockout corrections are turned off.
- **After the end of sales.** An item that is no longer sold has no stock and no demand, which looks like a long stockout. Its periods after the end of sales are never marked and stay as recorded, and they are left out of the expected demand that other periods are compared with.
  - *Which items:* those of master data whose `end_date` has passed, that are inactive (missing from the last full load), or that are discontinued without a date.
  - *Since when:* the period after the one with the `end_date`. Without a passed date, the period after the last one that had stock, or that sold without a balance. A period whose first and last balances are empty had none.
  - *Recorded:* the first step that needs them writes the items to the run's `items_not_sold`. Later steps and retries read that table, so a later load of master data does not change the run. A run without inventory reads and writes nothing of this.
- **Before the launch.** An item that is not sold yet has no stock and no demand either. The periods that ended before its `launch_date` in master data are never marked and stay as recorded, and those without stock are left out of the expected demand, as above. The period with the launch date can be a stockout. An item without a `launch_date` has no such periods: a stockout that starts the history looks the same. The run records the launch dates after the first day of its window in `item_launches`, as it does `items_not_sold`. A stockout next to either end of an item's sales is found in full, but its fill (§4.1, steps 2 and 5) also sees the recorded zeros beside it and can be too low.
- **As-of.** Only balances dated inside the run's complete periods are read, so a later balance changes nothing.

The stored history never changes: only the run's copy of the panel is marked. Each stockout's row in `corrections/` has `found_by`, `tenant` or `inventory`.

**In backtests** (`forecasting.api.backtest_series` with an inventory snapshot) they are found twice, for two uses:

- **What a model learns from.** Every origin finds them again from the recorded demand and the balances before it, then classifies and cleanses. Nothing found with later data is reused. The dates of an item's sales are the one exception: master data is read as it is now, and an end without a date is deduced once from the balances, up to the holdout for the rolling origins and up to the as-of date for the holdout. Filling those periods instead would choose models on demand that never came back.
- **What is scored.** A period after the origin that inventory says was limited by a stockout is not scored, chosen by or calibrated on. This needs the balances of that period, so no model sees it. For the rolling origins it is found in the history before the holdout.

**In a forecast run** the inventory snapshot is optional and part of the run's manifest (§12.1). Profiling, the backtest and the final forecast use the same one, and the final forecast trains on the whole history as an origin does: the stockouts found are filled with their expected demand, from an item's launch to the end of its sales. A run without one knows only the stockouts that the tenant's file marks.

- **Asked for run by run.** `inventory_snapshot_id` of `POST /v1/forecast-runs` names it. Nothing takes one by default: wrong balances raise a forecast, and a run with and one without the same balances can be compared.
- **Scheduled runs** repeat the scope's published run. When it had an inventory snapshot, they take the newest of the same grain; when it had none, they have none.
- **Accuracy** of a run with an inventory snapshot and of one without are not of the same periods: the first does not score those found to be without stock.

**Known limits:**

- The time before an item's first delivery looks like a stockout too, and is filled with its later level when the history has zeros and empty balances there ([#388](https://github.com/VoryxalSoftworks/project-horizon/issues/388)).
- An item that master data still lists as active and on sale, though it is not, is filled as before. When the end has no date, all of the final run of periods without stock counts as after the end: a real stockout just before it, and weeks in which the last units sold. An item whose balances are always empty stays as recorded.
- The recorded zeros after the end of sales pull the item's expected demand down, so a stockout before it is filled with less.
- With balances rarer than the demand periods, a stockout in which the item still sells a little is mostly missed: a sale between two empty balances leaves the periods between them as recorded.
- Stock that leaves without a sale, such as a transfer or a write-off, is not seen: a delivery that came and left that way between two empty balances looks like no delivery. Nor is a delivery first sold in the period of the second balance.
- A slow or made-to-order item whose balances are always empty, though it is never short, has its quiet periods between them filled, which raises its training target. With fewer than 4 other periods, nothing is marked in it.
- When the grain has a customer or a channel, a sale to another one is not seen in the series, so the periods between two empty balances can be filled although a delivery came.

## 5. Model zoo

| Family | Implementation | Role |
|---|---|---|
| Benchmarks: naive, seasonal naive, moving average, historic average | `statsforecast` | Always computed; the floor every model must beat |
| Exponential smoothing (AutoETS, damped trend) | `statsforecast` | Workhorse for smooth and erratic demand |
| AutoARIMA | `statsforecast` | Smooth series with autocorrelation |
| Theta / Optimised Theta / Dynamic Theta | `statsforecast` | Strong, cheap baseline (M3 / M4 competition winner family) |
| MSTL + ETS | `statsforecast` | Multiple seasonality (daily buckets, Phase 3) |
| Croston SBA, TSB, ADIDA, IMAPA | `statsforecast` | Intermittent and lumpy demand |
| **LightGBM global model** | `mlforecast` + LightGBM | Cross-learning across series; uses calendar, events, promotions, price and other drivers; quantile or Tweedie objectives |
| **Time-series foundation models** (Chronos-Bolt class; TimesFM / Moirai class evaluated) | Hugging Face weights, served in Ray (CPU for small variants, GPU optional) | Zero-shot candidate for short-history and new series; strong ensemble member |
| Neural global models (NHITS, TFT) | `neuralforecast` | Phase 2, only for tenants where backtests show a gain big enough to justify the GPU cost |

**Implemented** (`horizon.ml.challengers`, `forecasting.api.CHALLENGERS`): seasonal naive in numpy, and the first challengers on `statsforecast`: **ETS** (AutoETS over the non-seasonal models with or without a damped trend, `ZZN`; its own prediction intervals give the quantiles) and **TSB** (`alpha_d = alpha_p = 0.1`; quantiles from its in-sample one-step residuals). A series starts at its first known period, a missing period takes the last known value, and a series too short for a model (fewer than 8 known periods for ETS), or one it cannot fit, gets the mean of what is known. TSB's quantiles have the same width at every lead time, and its p50 is the point plus the median residual, below the point on intermittent series; calibration (§9) corrects both. The seasonal ETS space (`ZZZ`) costs about 17 times more per series (52 ms against 3 ms on 200 weeks) and waits for the cluster runner (§12); seasonal naive carries the yearly season into the choice until then. The **LightGBM global model** (`lgbm`, #27) competes with them in every run: its features and cost are in §5.1.

For intermittent and lumpy demand, **Croston**, **SBA** (Croston with the Syntetos-Boylan correction of its upward bias) and **ADIDA** join TSB. Their quantiles also come from their in-sample one-step residuals. Like every challenger, they compete on every series, and the backtest keeps the one with the lowest error. IMAPA and the optimised Croston are not included: they cost about 18 s and 2.4 s per 10,000 series. On the M5 subset (`m5-ca1-weekly`, 3,049 series, 1,109 of them intermittent or lumpy in the training window), the benchmark scores those series apart (`intermittent_*` metrics):

| Model | WAPE, all series | WAPE, intermittent and lumpy | One thread, per 10,000 series (264 weeks) |
|---|---|---|---|
| seasonal naive | 0.654 | 0.879 | 0.1 s |
| ETS | 0.442 | 0.557 | 38 s |
| TSB | 0.436 | 0.577 | 0.6 s |
| Croston | 0.456 | 0.631 | 0.7 s |
| SBA | 0.457 | 0.635 | 0.8 s |
| ADIDA | 0.435 | 0.561 | 16 s |
| Theta | 0.444 | 0.554 | 43 s |
| naive | 0.500 | 0.600 | 3.6 s |
| drift | 0.508 | 0.606 | 3.5 s |
| mean | 0.554 | 0.701 | 3.5 s |
| window mean | 0.456 | 0.613 | 0.6 s |
| AutoARIMA, on request | 0.434 | 0.552 | 790 s |

The benchmark puts a period before a series' first sale outside the classification, as not yet launched. These costs are for weekly series. ADIDA's cost grows faster than the history: about with its square, and more on sparse series. It takes 3.7 s per 10,000 series on 143 weeks of synthetic demand, and 16 s on the 264 weeks of M5, which is sparse. Daily buckets (1,500 days) would take about 15 min per 100,000 series per forecast; they wait for the cluster runner (§12). For a run of 100,000 series with 264 weeks of history, the three add about 3 min per forecast on one core. A run forecasts six times (four rolling origins, the holdout and the future), so they add about 18 min. ETS stays the largest cost.

**Theta** and the **naive family** complete the statistical zoo (#26), and every run computes them:
- **Theta** keeps the yearly season where statsforecast's test finds it (autocorrelation at the season's lag, 90 %, from two seasons of history): it forecasts the series without the season and puts it back. The decomposition is multiplicative when demand is above zero everywhere, otherwise additive. On weekly series the test rarely passes with less than about four years, so on shorter history Theta is non-seasonal and seasonal naive carries the season. The optimised and dynamic variants cost about twice as much for the same family, so they are not included.
- The naive family is **naive** (the last value), **drift** (a random walk with drift), **mean** (the mean of the history) and **window mean** (the mean of the last 13 periods). They cost little and are floors next to seasonal naive.
- **Quantiles:** Theta and the first three give theirs from their own prediction intervals, like ETS. The window mean takes the quantiles of the errors the same mean made one period ahead over the history, centred on their median so its p50 is the point.

**AutoARIMA** (`challengers.MODELS`, not `CHALLENGERS`):
- **Search space:** p and q up to 2, d up to 1, no season, stepwise and approximate; the seasonal search would cost about 60 times more again.
- **Cost:** about 20 times ETS, about 13 h of one core for a run of 100,000 series, against the 5 h compute window (§12). So a run does not compute it, and the benchmark scores it with `--every-model`. It joins the challengers when the cluster runner splits the series.

**Cost of a run:** for 100,000 weekly series with 264 weeks of history, the default challengers without the pretrained one take about 18 min per forecast on one core, so about 1 h 50 min for a run's six forecasts. The pretrained model (below) adds 53 to 81 min. Theta and the naive family account for about 9 min of each forecast. Each origin writes one table per model, 11 instead of 6, and holds the point forecasts of every model, about 125 MB per origin for 100,000 series and 13 periods.

**Implemented: pretrained models** (`horizon.ml.foundation`; #100): **Chronos-Bolt small** (`chronos_bolt_small`, 48 million parameters, Apache-2.0), zero-shot, through `chronos-forecasting` on PyTorch.

- **Forecasts:**
  - The model reads the last 156 periods of each series (three seasons of weeks); an unknown period is masked.
  - Its quantiles come at the run's levels: interpolated between its own (0.1 to 0.9), and the nearest outside them. The point is the median.
  - It runs on a GPU when torch sees one, and on the CPU otherwise, with as many threads as the process has CPUs (its cgroup quota in a pod).
  - A run that names it forecasts at most 64 periods, in its horizon and its backtest's: beyond them the model repeats its batch nine times per further 64, about ten times the cost for 90 days.
- **Weights:** `models/<name>/<revision>/` in the lake bucket, outside every tenant prefix ([data platform §3](02-data-platform.md#3-lake-layout)).
  - The code pins the upstream revision and the SHA-256 of every file (`horizon.core.model_weights`). Safetensors and JSON only: no format that runs code when it loads.
  - The operator publishes a version once (`python -m horizon.entrypoints.admin publish-weights`). The worker fetches it into a local cache and checks every file before loading it. `HORIZON_MODEL_CACHE_DIR` may be any directory, such as an `emptyDir` volume: the files go to a directory of the process's user id inside it, private to that user (0700), and a directory that another user owns or may write is refused. Weights of an older pin stay there until the volume goes, about 200 MB each.
  - A run that names the model also names the weights' version in its configuration. Without the weights in the lake, with other bytes, or on a worker without the `foundation` group, the run fails with `model_weights_unavailable`, which no retry changes.
  - **After a new pin**, a finished run of the old one stays readable: its history, accuracy, inventory policies and exports. It is never computed with again, as after a change of method version: a run still to be computed fails, and a schedule that repeats it is refused until a new run is published.
- **A default challenger** (#298) of every run asked for through the API, with these exceptions. The run's configuration lists its models, so it says which applied:
  - **A run over 64 periods**, in its horizon or its backtest's, goes without it. Pinning the model in such a run is refused, and the published run's pins of it are left out.
  - **`HORIZON_PRETRAINED_MODELS`** says whether an environment has it: on in the deployed ones, off in `local`, `ci` and `preview`, whose lake has no weights. A pinned one stays in the run, which then fails without them. To use it locally, publish the weights ([development workflow](../03-engineering/development-workflow.md)) and set the variable to `true`.
  - **A schedule** repeats the models of its scope's published run, so it has the model once someone starts and publishes a new run.
- **The compute worker takes no work until it has the weights**, fetched and checked. So a first deploy to a lake without them fails and rolls back, and no run does ([workers §4](../04-operations/workers.md#4-the-order-of-a-deploy)).
- **Scores** on `m5-ca1-weekly` (3,049 series, 264 weeks, one holdout of 13; `python -m horizon.benchmarks run m5-ca1-weekly --pretrained chronos_bolt_small=<directory>`):

  | Model | WAPE | MASE | Pinball loss | 80 % coverage | Per 10,000 series, one thread |
  |---|---|---|---|---|---|
  | seasonal naive | 0.654 | 1.426 | 0.203 | 0.77 | 0.1 s |
  | ETS | 0.442 | 1.076 | 0.143 | 0.79 | 39 s |
  | TSB | 0.436 | 1.068 | 0.144 | 0.69 | 0.6 s |
  | Chronos-Bolt small | 0.437 | 0.987 | 0.137 | 0.80 | 53 s |

- **Memory:** about 500 MB per compute process (PyTorch 300, the model 200), and about 130 MB more while it forecasts, measured with random weights on Windows. That part does not grow with the run, since series go through in blocks. The panel adds about 40 bytes per series and period of context.
- **Cost:** about 9 min per forecast of 100,000 weekly series on one core (the CPU wheels of PyTorch; four threads halve it), so about 53 min for the six forecasts of a run, and 81 min on a desktop CPU of 2013. That is inside the 5 h window (§12) next to the statistical zoo. On one core, before LightGBM, the window holds between 155,000 and 185,000 series with it, and about 270,000 without. Larger runs need the cluster runner (#23).
  - The cost grows with the context: 260 periods instead of 143 cost about 1.8 times as much.
- **Dependencies:** the `foundation` group (`chronos-forecasting`, `torch` from the PyTorch CPU index, so a Linux install pulls no CUDA). Only the worker and the benchmark install it, and only `horizon.ml.foundation.chronos` imports it. A GPU image chooses its own index (#90).

**Why this mix:** published forecasting competitions (M4, M5) and our own design-partner backtests guide the default. For typical B2B weekly demand, well-tuned statistical models and gradient-boosted global models with good features are hard to beat. Foundation models are now competitive zero-shot and particularly useful where history is short. Ensembles of diverse models usually beat any single model. We keep the zoo open so the **backtest decides**, not opinion. See [ADR-0008](../02-adr/0008-forecasting-model-strategy.md).

### 5.1 Features for global models

**Implemented: the global model** (`horizon.ml.global_model`, `lgbm` in `forecasting.api.CHALLENGERS`; #27). One LightGBM model per quantile (objective `quantile`; the median is the point forecast) is trained on every series of the run at each origin: the rolling origins, the holdout and the forecast.

- **One feature pipeline** (`global_model.frames`, lags and windows by `mlforecast`), the same at every backtest origin and in the forecast:
  - lags 1 to 4 and the seasonal lag of the target, its rolling mean over 4, 13 and a season, and its rolling standard deviation over 13;
  - the series' demand class at the origin;
  - the run's calendar features of the series' location (below) in each period, the forecast periods included: they are known ahead, and only events known at the as-of date are in them (`horizon.ml.calendar.ahead`).
- **Target:** the cleansed history divided by each series' scale, the mean of its known demand over the last season (over all of it when that is zero), so large and small series share one model. Forecasts are recursive: later lags are the model's own forecasts, each quantile's model its own, so the interval widens with the lead time and calibration (§9) sets it per lag.
- **Where it runs:** the parts of the series are cleansed through the runner as for every model; the global model then trains once on all of them, in the worker's process (`backtest.GlobalModel`). Statistical models keep running part by part.
- **Bounded cost and the same result on a retry:** at most 2 million training rows (the latest periods of every series, then a fixed sample), `deterministic` LightGBM and a fixed seed. It trains on as many threads as the process has CPUs (its cgroup quota in a pod), at most 4, and the number of threads does not change the forecast. Trainings at once in one process take turns when they do not fit in its CPUs (`horizon.ml.cpus`). A change of the series' order changes the rows LightGBM samples, so the result is the same for the same inputs, not for the same series in another order.
- Not yet: item and location attributes, prices and other drivers, log or Tweedie targets, and a stored model (it is trained at each origin and not kept).
- **Benchmark** (`synthetic-default`, 20,000 weekly series, 143 weeks of history, 13 forecast, without a calendar: the dataset has no events): **40 s** to train and forecast on four threads, against 71 s for ETS and 1.1 s for TSB. WAPE **0.67** against 0.81 (ETS), 0.80 (TSB) and 0.95 (seasonal naive); pinball loss 0.23 against 0.26, 0.24 and 0.32; coverage of the 80 % interval 0.85 before calibration. Its bias is **−0.34**: the median of intermittent demand is below its mean, so the point forecast sells less than the mean. The per-series choice weighs that through its absolute error; a mean point forecast (a Tweedie or L2 objective next to the quantiles) is the fix when bias matters to the tenant.

| Group | Features |
|---|---|
| Calendar | week of year, month, quarter, days in bucket, working days (Brazilian calendar), weeks to / from major commercial dates |
| Events | holiday flags (national / state of the location), promotion active / depth / mechanism, custom tenant events, lead / lag windows |
| Lags & windows | lags 1..k, seasonal lags, rolling mean / std / quantiles / zero-share, expanding mean, exponentially weighted means |
| Static | hierarchy nodes (target-encoded), item attributes, location type and region, ABC / XYZ / demand class |
| Drivers (P2) | net price and relative price vs. category, weather anomalies, macro indicators (monthly) |
| Target transforms | log1p for smooth demand; none + Tweedie loss for intermittent; scaling per series (mean of last 52 weeks) |

Leakage is prevented by construction: features are computed by `mlforecast` with explicit availability lags, and drivers carry an `available_at` timestamp. Only values known at the forecast origin are used (for example planned promotions, but not realised prices).

**Implemented: calendar and events** (`horizon.ml.calendar`, `forecasting.api.read_calendar_features`; #98). Cleansing reads them to keep the peaks they explain (§4.1, step 6), and the global model reads them as features (below).

- **Holidays** of a location, for any year from 1950 to 2100:
  - national and state holidays from the `holidays` package;
  - Carnaval, Ash Wednesday, Corpus Christi, Christmas Eve and New Year's Eve as `optional` days. Retail treats them as holidays and industry often does not;
  - municipal holidays on fixed dates from `horizon/ml/calendar/municipal.toml`, by IBGE code. It starts with the state capitals; Brasília's holidays are the Federal District's, and a date that is already a state holiday is left out. Locations of a municipality without its own holidays share their state's work and cache. Each line names its sources, and other municipalities are added by a pull request with sources, or by a tenant as events.
  - A day counts once, as its first kind (national, state, municipal, optional).
- **Place of a location:** `state` (UF) and `municipality_code` (IBGE) in the `locations` contract ([canonical contracts](../03-engineering/canonical-contracts.md)). A location without them gets national holidays only, and the run logs how many have none.
- **Commercial dates** by rule: Dia das Mães, Dia dos Namorados, Dia dos Pais, Dia das Crianças, Black Friday and Natal.
- **Tenant events** (`forecasting.events`, `POST/GET/DELETE /v1/events`): holiday, promotion, campaign, closure or other, with first and last day (at most 367 days) and the locations they apply to (none: all).
  - An event is never changed: a change is a deletion and a new event.
  - A tenant has at most 10,000 events that are not deleted.
- **Features**, per location and period (`calendar_features`, one table per run):
  - days in the period and working days (Monday to Friday, without the location's national, state and municipal holidays);
  - holidays by kind;
  - for each commercial date, whether it falls in the period, and whole weeks to the next and from the last, capped at 8;
  - days of tenant events by kind, in the period, the next one and the previous one (leads and lags).
- **One table per run:** a run makes it first, before profiling, from the first period of its window to the last of its horizon, for the locations of the snapshot's rows in the window (one more read of those files). Profiling, the backtest's origins and the forecast read their rows from it, so all of them see the same features. Locations that share a place and the same events share their values: the cost follows distinct groups, and the table is locations × periods of 16-bit integers, built once without a sort (5,000 locations × 300 weeks: 1.5 million rows, about 140 MB). Daily runs over many locations make large tables: 50,000 locations × 1,500 days would be 75 million rows, and are not supported by this one table yet.
- **Known at the as-of date:** a run reads only the events recorded before its registration and before the end of its as-of date, and not deleted by then. The same moment filters deletions, so every attempt of a run reads the same events, and an event recorded later never reaches it. The table's metadata names the calendar's version (the `holidays` version and the SHA-256 of the municipal file); a deploy that updates the calendar while a run retries keeps the table the run made.

## 6. Backtesting

**Rolling-origin cross-validation**, trained on the cleansed target and scored against the recorded demand:

- **Windows:** default 4 rolling origins, spaced by one horizon-step block (for example 4 × 13 weeks for weekly buckets). They are used for **model selection and interval calibration only**. Each forecasts as many periods as the holdout has, and the last of these windows ends where the holdout starts, so no origin touches the holdout.
- **Untouched holdout:** a final window (default the last 13 weeks) is held back. It is scored once, after the model choice and calibration are frozen, and is the number reported to planners and used in exit criteria. Nothing is tuned on it. The code keeps the order: the choice is computed from a history that does not contain the holdout, and is stored before the holdout is forecast.
- **What is scored:** the recorded demand, not the cleansed one. Scoring against corrected demand would hide the errors that the corrections remove, and correcting the test periods would need data from after the origin. Periods that are missing or limited by a stockout, marked by the tenant or found from inventory (§4.2), are not scored, since their true demand is unknown; they are counted.
- **Horizon:** evaluated at the lags that matter to the business (for example weeks 1 to 4 and 5 to 13). The holdout is as long as the longest lag reported, so weeks 14 to 26 need a holdout of 26 weeks. Each tenant sets a **decision lag** (often the lead time) that drives selection.
- **Metrics:**
  - Point: **WAPE** (primary, volume-weighted), **bias** (sum of errors / sum of actuals), **MASE / RMSSE** (scale-free, for comparing across series).
  - Probabilistic: **pinball loss** per quantile, **scaled CRPS** (approximated by averaging pinball loss over the quantile grid), **coverage** of the 80 % interval.
  - We avoid MAPE as a selection metric (undefined at zero, biased towards under-forecasting) but report it because customers ask for it.
  - **Zero demand:** WAPE is Σ|forecast − actual| / Σ actual over all series and periods in the scope, never an average of per-series WAPEs. A scope whose actuals sum to zero has no WAPE: we report absolute error in units and the share of periods forecast above zero. Series with no demand in the window are ranked by absolute error, not WAPE.
- **Breakouts:** every metric is also reported for intermittent and lumpy series and for the top value class (ABC = A), because an aggregate score can hide a costly miss in either group. Classes are fixed from the history before the holdout. Class A is the series that make the first 80 % of the value in the last season before it, or of the quantity when the history has no values.
- **Weighting:** selection scores are value-weighted (revenue or margin), so the system optimises what the business cares about.

Backtest outputs ([data platform §3](02-data-platform.md#3-lake-layout)) are kept with the run, so the UI can show "how this model would have done" for any series, and the accuracy dashboards can drill down. `backtest/` has one finished table per origin and model, so a retry repeats only the missing ones and memory holds the rows of one model at a time.

**Implemented** (`horizon.ml.backtest`, `forecasting.api.backtest_series`): WAPE, bias and MASE for the decision lag, other lag ranges and the whole horizon, by demand class and for class A, with seasonal naive always computed. The holdout's quantiles are scored too: the coverage of the interval from the lowest to the highest quantile (p10 to p90, the 80 % interval) and the pinball loss summed over periods, divided by the demand and averaged over the quantiles (scaled CRPS). They are calibrated first (§9). The value-weighted error is used to choose for a group of series (§7); MAPE and RMSSE are not built yet. The series are forecast in parts through a runner: one by one or on several threads now, on a cluster later (§12). 100,000 weekly series with five years of history, five origins and seasonal naive take about 70 s on one thread and 30 s on four, with less than 1 GB, without storage.

**Choice:** §7 says how the models of a series are chosen. **The rule before #28** (`horizon.ml.backtest.choose_lowest_error`) stays for the runs registered with it: for each series, the model with the lowest absolute error at the decision lag over the rolling origins; seasonal naive stays on a tie and on a series with no scored period. The holdout scores the choice and is never read by it. Runtime in process, one forecast of 13 weeks per series on 143 weeks of history (`synthetic-default`, 20,000 series, `python -m horizon.benchmarks run synthetic-default`): seasonal naive 0.04 s, **ETS about 31 to 33 s and TSB about 0.6 s per 10,000 series on one thread**. On four threads ETS takes 34 s and TSB 1.2 s per 10,000: both hold the GIL, so threads do not help, and processes or the cluster runner (§12) will. A backtest multiplies this by its origins: for 100,000 series, ETS is about 5.5 min per origin and 27 min for four rolling origins and the holdout on one core. On that dataset ETS and TSB both beat seasonal naive (WAPE 0.81 and 0.80 against 0.95).

**Known limit:** a snapshot holds the latest version of the history. A correction that the tenant sent after an origin is visible at that origin.

## 7. Model selection and ensembling

```mermaid
flowchart LR
    BT["Backtest scores<br/>per series × model × window"] --> FIL["Filter: drop models<br/>worse than seasonal naive<br/>on the decision lag"]
    FIL --> SEL{"Series has enough<br/>backtest windows<br/>and volume?"}
    SEL -- yes --> PS["Per-series choice:<br/>top-k ensemble<br/>(inverse-error weights)"]
    SEL -- no --> PC["Per-class choice:<br/>best ensemble for the<br/>demand class × ABC cell"]
    PS --> STAB["Stability rule:<br/>keep previous champion unless<br/>new one is better by > δ"]
    PC --> STAB
    STAB --> CH["Champion recorded in<br/>series_model_selection"]
```

**Implemented** (`horizon.ml.selection`; #28), from the rolling origins alone, at the decision lag:

1. A model with a larger absolute error than seasonal naive is out. Where nothing beats seasonal naive, it stays alone.
2. The best 3 of the others are averaged, points and quantiles, weighted by the inverse of their error. One with more than twice the error of the best is left out.
3. A series scored in less than half of the periods takes the choice of its demand class × value class, made the same way from the group's value-weighted errors. A group of fewer than 30 series takes its demand class's choice, and a demand class that small takes the choice of all series.
4. Ties go to the order of the models, so the same errors give the same choice.

The run stores the weights (`selection_weights`), and `selection` names the models averaged (`ets+lgbm+tsb`). The average has its own calibration (§9). The rule's name and version are in the run's configuration. A run registered with the rule before keeps it, and **a schedule repeats the configuration of its scope's published run, so it stays on the rule before until a run started through the API is published for that scope.**

Why this rule: compared on the M5 store CA_1 (3,049 weekly series) with the rolling origins only, learning on three and scoring the fourth, the average of three had a WAPE of 0.487 (value-weighted 0.498), the best single model per series 0.498 (0.509) and seasonal naive 0.639 (0.677). **It is not always the most accurate choice:** on the holdout of the same store it had a WAPE of 0.448 at the decision lag, better than the single best per series (0.454) and seasonal naive (0.607), but worse than LightGBM (0.426) or Croston (0.430) for every series. On the rolling origins, which are all that a choice may see, LightGBM for every series was level with it (0.487, value-weighted 0.510). Both limits, half of the periods and 30 series, hardly change that error. In the final forecast each model is fitted once, for the series that use it: on that store it took 22 s instead of 16 s, about 3 % more for a run's models, whose five backtest origins take 218 s.

Why the limit of twice the best error: in a test with planned promotions, where demand triples and only LightGBM reads the calendar, the best model alone had a holdout WAPE of 0.104, the average without the limit 0.185 and with it 0.113. On M5 the limit changes neither the error nor the coverage.

**From one run to the next** (#402). A run is compared with its scope's **published run**, the one there was when it was asked for or due. The configuration names that run (`stability.previous_run`) and the margin, so repeating the run gives the same results whatever is published later.

- **The margin:** a series takes the new models only when their absolute error, at the decision lag over the rolling origins, is lower than that of the old ones by more than 5 % of it. Otherwise it keeps its models **and** their weights. The new choice is judged with weights learned without each origin, as in §9; the old one with the weights the earlier run stored. So a kept choice can be up to 5 % worse than the new one there, and than seasonal naive: that is the price of a forecast that does not jump. A series the earlier run did not have, or whose models this run does not have, takes the new choice.
- **Never the holdout:** a run is not compared with one that chose from periods inside its own holdout, such as one with a later as-of date or a shorter holdout, nor with one of another grain. It then chooses as a scope's first run does.
- **Pinned models:** a run can be asked for with `pins`: a model and the codes (item, location, customer, channel) of the series that must use it. All the keys of the grain name one series, fewer a group, such as an item in every location. A key that the data does not have is refused (`422 invalid_run_request`); a code that no series has pins nothing. The pin with the most codes wins, then the first. The model has the whole weight, the margin does not apply, and the series is calibrated and scored on the holdout like any other. A run asked for without `pins` has those of the published run, and an empty list removes them; scheduled runs repeat them. A removed pin leaves its model as the old choice, which the margin keeps like any other.
- **Recorded:** in a run that is compared or has pins, `selection.decided_by` says why a series has its models: `rule`, `kept` or `pinned`. A scope's first run without pins, and the runs registered before, have neither the setting nor the column.

**Not built yet:** pinning a product category or another level of a hierarchy, and a median ensemble among the candidates. The design:

- **Per-series selection** for series with enough data; **per-class** selection otherwise. This avoids overfitting the selection to noise on short or sparse series.
- **Top-k ensembles** (default k = 3) with weights from inverse backtest error. Simple median ensembles are kept as a candidate because they are hard to beat.

## 8. Hierarchical reconciliation (Phase 2)

Forecasts produced at different levels (SKU-location, category-region, total) do not add up. Reconciliation makes them coherent and usually improves accuracy at every level.

- Methods: **bottom-up**, **top-down by forecast proportions**, **MinT with shrinkage**, using `hierarchicalforecast`.
- The default is chosen per tenant by backtest; MinT-shrink is typically the strongest.
- Probabilistic reconciliation uses bootstrap sample paths or normal approximation, depending on the method.
- In the MVP, forecasts are produced at the leaf (forecast level) and aggregated bottom-up. Coherence is guaranteed by construction; reconciliation adds accuracy, not correctness.

## 9. Uncertainty and calibration

- Native quantiles where the model supports them (LightGBM quantile objectives, foundation models).
- Statistical models: model-based intervals, then **conformal calibration** using the backtest residuals per class and horizon step. Empirical coverage of the 80 % interval is monitored and should stay between 75 % and 85 %.
- Quantiles are kept monotone (sorted) and non-negative.
- **Implemented** (`horizon.ml.calibration`; #27): every model's quantiles, LightGBM's too, are calibrated on the **rolling origins** and checked on the **holdout**, which is never tuned on (§6). For each model, demand class, lag and quantile q, the shift is the q-th quantile of the residuals (recorded minus quantile, divided by the series' MASE scale) over the rolling origins. A class with fewer than 200 residuals at a lag takes the shift of all classes at that lag; with fewer than 200 in all, there is none. The run stores the shifts (`calibration`) before the holdout is forecast. They shift the holdout's quantiles and the forecast's, and a lag past the backtest's horizon takes the last one. The holdout's coverage and pinball loss say how well they hold.
- **The average of a series' models** (§7) is calibrated on its own residuals. Those of an origin come from weights learned without that origin: judged by the errors that chose it, an average looks better than it is and its interval comes out too narrow. Two limits: with a step shorter than the horizon the origins forecast some of the same periods, and the ones that do not are used where there are any; with a single origin, its own weights are. The weights that a series keeps from an earlier run (§7) were learned on nearly the same periods, so its interval can come out a little narrow.
- **Measured coverage** of what a run publishes, on the holdout (`python -m horizon.benchmarks run <dataset> --chosen`). It must be between 75 and 85 %, for each class and lag with at least 200 periods too on `m5-ca1-weekly`. The command marks what is outside. On `synthetic-tiny`, which CI runs, only the whole is judged and the classes and lags are reported:

  | Dataset | Periods | All | Smooth | Erratic | Intermittent | Lumpy | By lag |
  |---|---|---|---|---|---|---|---|
  | `m5-ca1-weekly` | 39,637 | 82.5 % | 82.3 % | 84.3 % | 82.4 % | 82.6 % | 80.2 to 83.6 % |
  | `synthetic-tiny` | 2,600 | 82.9 % | 82.2 % | 84.0 % | 80.6 % | **88.5 %** | 78.5 to **88.5 %** |

  The one unclassified series of each dataset, 13 periods, is not judged.

  The lumpy class of `synthetic-tiny` is 36 series, 468 periods, and is outside the band. The same profile with four other seeds gives it 82.4, 82.8, 82.8 and 82.7 %, so this is the sample and not the method: periods of one series are not independent, and a few hundred of them say too little. Four of its 13 lags, with 200 periods each, are above 85 % too.
- For lumpy series, quantiles come from a bootstrap of demand occurrence × size, because parametric intervals are meaningless there.
- **Ranges above the series:** the p90 of a category is not the sum of its items' p90s. **Implemented** (`horizon.core.ranges`; #401): the run stores what its average missed at each rolling origin and lag, per series (`forecast_errors`, 52 numbers with 4 origins of 13 weeks), with weights learned without that origin and scaled to the level the series has now. Errors of the same origin and lag line up across series, so **the errors of a group are the sum of its series' errors**. The k-th lowest and highest of those sums, k = ⌊(n + 1) × 0.1⌋ (the 5th of 52), are added to the group's summed forecast, for every period alike. Nothing is drawn at random.
  - **Any group:** the run stores nothing about hierarchies, so a version made after it can group its series too. The API offers the total and each item, location, customer or channel; the planning grid has the nodes of a plan's hierarchies, with its open rows and filters ([API §4](09-api-design.md#4-bulk-data-endpoints), [#418](https://github.com/VoryxalSoftworks/project-horizon/issues/418)). A group of one series has the series' own calibrated range.
  - **Weeks only:** a month or a quarter of a weekly run has no range. For a run of days or months, `GET /v1/forecast-runs/{id}/ranges` gives the range of its own periods, though coverage was measured on weekly data only; the planning grid has ranges for weekly runs alone. On M5, 4-week sums were covered 72.7 to 76.1 % at the item level, under the band. The stored errors keep the order of the weeks, so a month can come later.
  - **Limits:** four origins are fewer independent facts than 52 errors look. A shock that none of them had is outside every range, most of all at the top levels. An origin and week where a series was not scored holds no error for it (null, not zero): a new item adds to the forecast and not to the range, so a group that is mostly new items has a range that is too narrow, and one of several new items alone has none. A single series always has its own calibrated range, measured or not. Under 9 errors there is no range. A forecast may go further ahead than its backtest: those periods get the same width, and nothing measured it. The grid's answer says how many periods and how many series were measured.
  - **Runs without ranges:** those made before #401 or with the rule before #28, which a schedule may still repeat (§7).
  - **Measured coverage of the 80 % range** on the ten M5 stores (30,490 series), each store run by itself, on the holdout, for every pair of a product and a location level, as the rows of the grid nest. The number of group × week periods is in brackets. `python -m horizon.benchmarks run m5-weekly --chosen` measures the same with the ten stores in one run. A level is judged from 200 periods on, and must be between 75 and 85 %. The ranges of the other levels are served by the same rule and are **not judged**; no answer marks them, since the levels of M5 are not those of a tenant:

    | Product × location | Store | State | All |
    |---|---|---|---|
    | Item | 80.1 % (396,370), the series' own range | 77.3 % (118,911) | 77.3 % (39,637) |
    | Department | 81.4 % (910) | 83.2 % (273) | 86.8 % (91), not judged |
    | Category | 81.0 % (390) | 88.9 % (117), not judged | 89.7 % (39), not judged |
    | All | 85.4 % (130), not judged | 89.7 % (39), not judged | 100 % (13), not judged |

    The first cell is of one run with the ten stores. On the 13 weeks before the holdout, the levels measured there were between 75.4 and 78.9 % where there were enough periods.

## 10. Accuracy measurement in production

Backtests tell us how a model *would* have done. **Frozen snapshots** tell us how the *published plan* actually did:

1. A published plan version freezes as its first period begins. It is the snapshot for every lag: its run is pinned, its edits are never overwritten, and a period's place in the plan is its lag.
2. When actuals arrive, `PlanAccuracyWorkflow` compares the frozen plans with them, period by period and at every level ([planning engine §6](05-planning-engine.md#6-forecast-value-added-fva), #32). Implemented for the statistical forecast and the consensus, by adjuster.
3. The aim is the whole **FVA waterfall**: naive → statistical → sales input → marketing input → consensus. Each layer's accuracy shows whether that step added or destroyed value.

These numbers are the product's proof. They appear in the demand review, the executive summary and the customer success health score.

## 11. Explainability

For each series and forecast, the API and UI provide:

| Explanation | How |
|---|---|
| What model and why | Champion, demand class, backtest scores of all candidates, the stability rule decision |
| Decomposition | Level, trend, seasonality, event effects (ETS / STL components; LightGBM contributions grouped by feature family) |
| Driver contribution | TreeSHAP values aggregated by feature group (calendar, promotions, price, lags) for global models |
| Change vs. last run | Delta of the next-N-periods total with the largest contributors (new data, model change, event change) |
| Similar series | Series with similar profiles and their accuracy (useful to argue for or against an override) |

The copilot uses these same explanation endpoints ([AI copilot](07-ai-copilot.md)), so it never invents a reason.

## 12. Compute architecture

**In process first.** Runs start on the `worker` itself (statsforecast is vectorised and fast), which is enough for the first local forecast (milestone M0.3) and small tenants. The run code is written against a runner interface, so the same code moves to a per-run Ray cluster when a measured run misses its time budget (milestone M1.1, `p1-ray`). The threshold (series count × horizon × quantiles × duration) is recorded from that measurement. The design below is the scaled-out target.

```mermaid
flowchart TB
    WF["ForecastRunWorkflow<br/>(Temporal)"] -->|"1 · mint run credentials<br/>2 · create RayJob"| NS
    subgraph NS["Namespace ml-run-{run_id}: one tenant, one run"]
        RJ["Ephemeral Ray cluster<br/>(KubeRay RayJob, sized to the run)"]
        RJ --> P1["Partition 1<br/>2–10 k series"]
        RJ --> P2["Partition 2"]
        RJ --> PN["Partition N"]
        RJ --> GM["Global model training<br/>(LightGBM, 1 task per class)"]
    end
    P1 & P2 & PN --> OUT["S3 outputs<br/>(run prefix only)"]
    GM --> OUT
    OUT --> LOAD["Load activity →<br/>ClickHouse"]
```

**Isolation rule: one tenant per isolated job environment.** Ray's own security guidance is that jobs sharing a Ray cluster are not isolated from one another (they share the object store, the cluster's processes and its credentials), and that isolation must be enforced *outside* Ray by using separate clusters. So no Ray cluster ever holds the data of two tenants, and in the MVP no Ray cluster outlives its run. See [ADR-0015](../02-adr/0015-isolated-forecast-compute-per-run.md).

- **Every run gets its own ephemeral Ray cluster** (KubeRay `RayJob`) in its own Kubernetes namespace `ml-run-{run_id}`, sized from the series count, on **spot** nodes provisioned by Karpenter. A small tenant's run is a single-pod cluster (head only); a large one fans out to many workers. The namespace is deleted when the run ends.
- **Network:** a default-deny NetworkPolicy in the run namespace allows traffic only between the run's own pods and to the S3 / KMS VPC endpoints. Ray's ports (GCS, dashboard, client) are reachable only from inside the namespace. The ML node pool has no internet egress.
- **Credentials scoped to the run:** the Temporal activity that starts the run (inside a verified tenant grant, [security §4.1](08-multi-tenancy-and-security.md#41-where-the-tenant-context-comes-from)) assumes the ML base role with an inline session policy that allows **read** of the run's input snapshot prefixes, **write** of `tenant={id}/outputs/forecast_runs/run={run_id}/*` only, and use of the tenant's KMS key only. The temporary credentials are placed in a Kubernetes Secret in the run namespace and expire within the run's time budget; the activity refreshes them for long runs. ML jobs have no database access.
- **Cost of isolation:** each run pays a cluster start-up of roughly one to three minutes (scheduling, image pull). Images are slimmed per role and pre-cached on the ML node pool to keep this low. For a weekly batch with a 60-minute budget this is acceptable; per-run clusters also make per-tenant cost attribution exact.
- **Revisit** only if start-up overhead becomes material (for example daily demand sensing in Phase 3). The fallback is a warm cluster **per tenant**, never one shared across tenants.
- The same rule applies to every other Ray workload (inventory policy simulation, scenario runs).
- Statistical models are fitted with `statsforecast` (Numba-compiled, vectorised). Throughput is in the thousands of series per second per core for simple models; AutoARIMA is the most expensive member, and it is skipped for intermittent classes.
- **Spot interruptions:** partitions are idempotent and checkpointed to S3. Temporal retries the failed partition on a new node, without restarting the run.
- **Indicative cost** (to be confirmed by benchmark in Phase 1): a full run for 100 k weekly series with 4-window backtesting is a few hundred core-hours at most; on spot capacity this is a few US dollars.

### 12.1 Run identity and publication contract

A run is identified by a permanent `run_id` and a **manifest**: tenant, input snapshot, inventory snapshot if it has one (§4.2), as-of date, horizon, configuration hash and code version. The same manifest produces the same results (seeded, versions pinned).

PostgreSQL decides what is visible, object storage holds immutable inputs and results, and ClickHouse holds queryable projections:

1. Workers write results under the run's prefix and an **output manifest** (files, row counts, checksums). The workflow verifies it before going on.
2. One PostgreSQL transaction marks the run `completed` and writes the outbox event that makes it eligible for publication.
3. If the run needs a serving projection, a worker loads it into ClickHouse **for that run_id**. The **published pointer** (per tenant and scope) moves to the run only after the projection is ready.
4. Every step is idempotent by `run_id`. A retry reuses the run ID and repeats any step safely. Until the pointer moves, planners keep seeing the previous complete run; a run is never half-visible and never published twice.

**Implemented** (`forecasting.api`, `ForecastRunWorkflow` on the `horizon-forecast` task queue): a run is registered in `forecasting.runs` with its manifest, as `running`. The configuration holds the window, the backtest and cleansing settings, the models, the choice rule and the method versions (that of the stockouts found from inventory only for a run with an inventory snapshot), with its SHA-256; the code version is the commit of the worker that registers it. The run profiles the series, backtests seasonal naive and the challengers (§5) with the per-series choice (§7), and forecasts the horizon after the as-of date with each series' chosen models (`forecast` table, point and quantiles). Every table's manifest lists its parts with their SHA-256. Before completion, the workflow re-reads every part against it and writes `output_manifest.json` (each table's parts, rows and checksums), whose SHA-256 the run keeps. Completion and the `forecasting.run_completed` event in `core.outbox` are one transaction. The pointer (`forecasting.published_runs`, one per tenant and scope) moves forward only: a run with an older as-of date that completes late never takes it back. Where ClickHouse is configured, the workflow loads the run's forecast and its snapshot's history into it after completion, on the `horizon-projection-load` queue, and publication waits until `forecasting.run_projections` records the load ([data platform §4](02-data-platform.md#4-serving-store-clickhouse)). A failed load leaves the run completed and unpublished. The compute step runs on its own task queue, `horizon-forecast-compute`, one run at a time per process, and heartbeats, so a lost worker is noticed in minutes and a cancellation reaches it; the small steps stay on `horizon-forecast` and never wait behind a compute. Runs start on demand (`start_forecast_run`, one workflow id per run id; through the API, `POST /v1/forecast-runs`, where the worker builds the manifest from the request when it registers the run, since the API does not have the `ml` group) and can be cancelled (`cancel_forecast_run`; through the API, `POST /v1/forecast-runs/{id}:cancel`, #636): a cancelled or failed run is marked so and never completes. Only the workflow marks a run, so the run's row decides when a cancellation meets the completion: a completion committed first stands, and the run is loaded and published as any other; a cancellation marked first makes the completion fail. Registering and ending a run take one lock per run. A run that ends before it is registered gives its place back in the same transaction, and a registration that comes later is refused. A failed run keeps why in `error_code`, a code of the closed list `RunFailure` (`forecasting.domain.runs`) and never the text of an error: what is not on the list is `run_failed`, and the worker's log has the cause. It is null for the runs that failed before #434. A run still `running` after 12 h 40 min, when its grant has expired, is read as `failed` with `run_lost`, since nobody can end it any more. The API refuses a request whose window cannot hold its backtest, or whose data has no period in the window. Between compute and verify, the inventory module's step segments the run's item-locations ([inventory §5](06-inventory-optimization.md#5-service-level-optimization)) on the compute queue: `ForecastRunWorkflow` calls it by name, so forecasting does not import inventory, and if it fails the run fails. That includes a run that waited more than its window for a compute worker the second time, though its forecast was made. A run started before the step existed goes on without it. Every step has a window, retries included (compute 5 h, segments 5 h, since they wait for the same workers, load 1 h, publication 30 min, marking a run that did not complete 2 h, each other step 10 min), and the grant is issued for their sum with a margin, 12 h 40 min, so a run that fails is still marked under a valid grant. Runs can also be scheduled per tenant and scope, daily or weekly at a local time in a time zone (`PUT /v1/forecast-schedules/{scope}`, [ADR-0020](../02-adr/0020-scheduled-tenant-starts.md)). The scheduler (`python -m horizon.entrypoints.scheduler`) starts each due run through `start_forecast_run`. A scheduled run repeats the scope's published run (configuration, horizon, grain, and compared with it, §7) on the newest snapshot of that grain, as of the period that holds the due date. A scope without a published run is skipped until it has one, and so is a start that would repeat a run already made (same snapshots, as-of date and configuration). A tenant has at most 100 schedules (`409 schedule_limit_reached`). Every start takes one of the tenant's places for runs at once (`application.run_places`, #284): a place is a run that is `running`, or a row of `forecasting.run_starts` whose run no worker registered yet. Starts of one tenant are counted one after the other under an advisory lock, in the transaction that starts the workflow. A scheduled start without a place waits, and the start that waited does not go before the tenant's newer work. Which caps hold, and where, is in [13 §5.3](13-hosting-substrates-and-sandbox.md#53-workload-limits). Each due time has its own run id, so a repeated start names the same run, and missed periods give one run. Delivering outbox events waits for the dispatcher (#271); the workflow moves the pointer itself, so publication does not depend on it.

**Forecast review** (#102). When the worker completes a run, it records the holdout error at the run's decision lag in `forecasting.run_accuracy`, in the same transaction: WAPE and bias over every series, for the chosen models and for seasonal naive. The API serves the review without the lake or the `ml` group:
- The runs, their manifests and their accuracy come from PostgreSQL.
- A run's series and one series' chart come from its ClickHouse projection, read as the tenant's reader. The chart holds the recorded history before the first forecast period (three seasons, or twice the horizon), the forecast with its quantiles, and seasonal naive.
- Seasonal naive is recomputed from the recorded history with the backtest's rule (`forecasting.domain.review`), so it can differ from the backtest's benchmark where cleansing corrected a period.
- `runs.published_at` is when the run first became its scope's published run; it stays when a newer run supersedes it.

The web app's review screen draws the chart with Apache ECharts and lists the same numbers in a table.

## 13. Configuration

Forecast configurations are versioned objects in PostgreSQL. Example (YAML representation):

```yaml
forecast_config:
  name: "Weekly SKU x DC"
  level: [item, location]
  bucket: W                 # W | M | D
  horizon: 52
  quantiles: [0.1, 0.25, 0.5, 0.75, 0.9]
  history_window_weeks: 260
  demand_measure: orders    # orders | shipments | invoices | pos
  calendar: br_national_plus_state
  cleansing:
    outliers: { method: median_mad, k: 4.0, respect_events: true }
    stockout_censoring: true
    structural_breaks: suggest   # off | suggest | auto
  candidates:
    include: [seasonal_naive, auto_ets, theta, auto_arima, croston_sba, tsb, adida, lgbm_global, chronos_bolt]
  backtest:
    windows: 4
    step: 13
    decision_lag: [5, 13]
    selection_metric: wape_value_weighted
    stability_margin: 0.05
  ensemble: { top_k: 3, weighting: inverse_error }
  reconciliation: bottom_up      # bottom_up | mint_shrink | top_down (P2)
  schedule: "0 3 * * MON"        # Monday 03:00 America/Sao_Paulo
```

## 14. Model governance

- Every run records: code version (git SHA), library lockfile hash, config hash, snapshot ID, random seeds, and a summary of the hardware used.
- A **release gate** protects changes to the engine: a nightly benchmark on anonymised design-partner datasets and public datasets (M5 subset, other public retail data) must not regress value-weighted WAPE or pinball loss by more than 1 % relative, or the change cannot be released ([testing strategy §5](../03-engineering/testing-strategy.md#5-ml-evaluation-gates)).
- Engine upgrades roll out per tenant with a **shadow run** first: the new engine runs alongside the current one for two cycles; the tenant is moved only if accuracy is equal or better.
