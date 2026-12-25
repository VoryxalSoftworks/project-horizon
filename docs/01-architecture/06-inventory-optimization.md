# 06 · Inventory Optimization & Replenishment

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-09 |
| **Related** | [Forecasting engine §9](04-forecasting-engine.md#9-uncertainty-and-calibration) · [Planning engine](05-planning-engine.md) |

Inventory optimization is where a probabilistic forecast pays off in money. It is also the clearest functional gap in the leading Brazilian competitor's published offer ([competitive analysis](../00-product/competitive-analysis.md)). We ship it in the MVP.

---

## 1. Scope by phase

| Phase | Capability |
|---|---|
| P1 | Inventory health (cover, excess, risk of stockout); ABC / XYZ segmentation; **service-level-driven safety stock and reorder points** per item-location; policy recommendations |
| P2 | **Replenishment suggestions** (purchase and transfer orders) with MOQ, lot multiples, lead-time variability, shelf life; **DRP** across a single-level network (plants / central DC → regional DCs); policy simulation |
| P3 | **Multi-echelon** inventory optimization (MEIO); capacity-aware supply (rough-cut) |

## 2. Inputs

| Input | Source |
|---|---|
| Demand distribution over the protection period | Quantile forecasts from the published (or working) plan version; consensus measure scaled by the statistical distribution's shape |
| Lead time and its variability | What the tenant sets, or `ItemLocation` master data (§4), refined with observed PO receipt history (actual vs. promised) when available |
| Review period | The same two (for example weekly ordering) |
| On hand, in transit, open supply, backorders | Inventory snapshots, open supply facts |
| Constraints | MOQ, lot multiple, max capacity, shelf life, supplier calendars |
| Economics | Unit cost, holding cost rate, stockout cost or target service level |

## 3. Policies

| Policy | When |
|---|---|
| **(R, S)** periodic review, order-up-to | Default for most B2B replenishment (weekly / bi-weekly ordering) |
| **(s, Q)** continuous review, reorder point and fixed quantity | Items with fixed lot sizes |
| **(s, S)** min-max | When the ERP's planning works with min / max |
| Make-to-order / no stock | Long tail where holding stock is uneconomic; recommended by the optimizer |

## 4. Safety stock from the forecast distribution

The protection interval is P = L + R (lead time + review period). Instead of the classic formula `z · σ · √(L)`, which assumes normal, independent demand and constant lead time, Horizon computes the **distribution of demand over the protection interval** directly:

1. Take the per-period quantile forecasts for the periods covering P.
2. Build the distribution of the **sum** over P. For smooth series, a moment-matched approximation (normal or gamma) with correlation estimated from the backtest residuals. For intermittent and lumpy series, Monte Carlo sampling (10,000 paths) from the per-period distributions, with lead-time uncertainty sampled from the empirical lead-time distribution.
3. The **order-up-to level** S is the quantile of that distribution at the target **cycle service level**. For a **fill-rate** target, the level comes from the expected-shortage function, solved by bisection.
4. Safety stock = S − expected demand over P (shown separately because planners think in safety stock).

This handles skewed, intermittent demand and variable lead times correctly. Those are exactly the cases where rule-of-thumb policies over-stock the long tail and under-stock volatile movers.

**Implemented: safety stock and reorder points** (`horizon.ml.safety_stock`, `inventory.api`, #33). After its segments, every forecast run stores the table `inventory_policies`: a row per item-location with its order-up-to level, safety stock and reorder point, and every number they came from. The run's output manifest covers it.

- **What a tenant sets.** `PUT /v1/inventory/policies` gives item-locations their own lead time, its standard deviation, review period and service level, and `PUT /v1/inventory/policy-defaults` the first three for the ones without. Each save is audited, is kept as new rows of `inventory.policies`, and counts from the next run registered. A row says where each value came from (`*_basis`).
- **From a file.** The master dataset `item_locations` ([data platform §2.5](02-data-platform.md), #454) gives item-locations their lead time, its standard deviation and review period. Each of the three is taken on its own: from the item-location's own policy, then from its master data, then from the tenant's default. The bases are `item_location`, `master_data` and `default`. A run uses the last load before it was registered. Demand without locations has no item-location, so it takes the policy and the default only.
- **Without a value.** A service level is the segment's (§5), a review period is 7 days, and a lead time without a deviation is constant. Without a lead time there are no levels, and `uncomputed` is `no_lead_time`: none is assumed. It is `horizon_too_short` when P is longer than the forecast, and `no_forecast` for a series that has none.
- **The interval** starts with the first period forecast. A period partly inside it counts for its share of the mean and of the variance, as if its days were independent.
- **Smooth and erratic demand, and series without a class:** a gamma with the mean and variance of the sum. A period's deviation comes from its p10 to p90. A variable lead time adds (demand per day)² × its variance.
- **Intermittent and lumpy demand:** 10,000 paths. Each period keeps its p10, p50 and p90, joined by lines, flat below the p10 and with an exponential tail above the p90. The length of the tail, and if need be a lower curve between the p50 and the p90, make its mean the point forecast, unless that is below 0.3 × p10 + 0.6 × p50 + 0.1 × p90, the lowest mean these quantiles allow: the difference is then part of the safety stock. Demand in fewer than one period of ten, whose p90 is zero, still gets stock: all of it is in the tail. In a period partly inside the interval, the demand of an intermittent or lumpy series comes at one moment, which is inside or not, and series that are correlated tend to share it. The draws are fixed, so a retry gives the same levels. An item-location with more than 16 series takes the gamma, with the deviation of these draws: a sum of many series is smooth.
- **Simulated lead times** are drawn from a gamma until there is a receipt history. `horizon_too_short` looks at the mean lead time only: a draw longer than the forecast goes on at the forecast's average demand, so a very variable lead time needs a longer horizon to be exact.
- **Correlation** is measured on the errors of the backtest, between the periods of a forecast and between the series of an item-location, over all the series of a demand class. A class with fewer than 200 pairs of errors takes the value of all, and a negative correlation counts as zero. With too few pairs in all, and in a run that does not average models, there is none and they count as independent. Each has its `*_correlation_basis`, which says which it was. The class of an item-location is that of the series with most of its demand.
- **Levels.** The target is the cycle service level. Safety stock can be below zero, for very skewed demand at a low level. The reorder point is the expected demand over the lead time plus the safety stock; with a review period of 0 it is the `s` of (s, Q).
- **Not yet:** fill-rate targets, (s, S), make-to-order, and lot sizes. The API does not answer with the results yet: its identity reads only exports in the lake, so they need a projection ([#455](https://github.com/VoryxalSoftworks/project-horizon/issues/455)).

## 5. Service-level optimization

Choosing a target service level per item is itself a decision. Horizon proposes targets by segment:

- **Default:** a matrix by ABC × XYZ (for example AX 98 %, CZ 85 %), which the tenant can edit.
- **Optimized (P2):** for a tenant-level budget of inventory investment, maximise expected fill rate (or minimise expected lost margin) across items. This is a separable concave problem solved greedily by marginal value per unit of investment.
- **Efficient frontier chart:** inventory investment versus expected service for the whole portfolio, with the current position and the recommended position. This is the chart that convinces CFOs.

**Implemented: segments and default levels** (`horizon.ml.segmentation`, `inventory.api`, #111). Every forecast run segments the item-locations of its history and stores one row for each in its table `segments`: the classes, what they were computed from, and the segment's service level. The run's output manifest covers the table, so the segments of a run never change.

- **ABC** is by the recorded value of the last season before the as-of date, or by quantity when no row used of that season has a value, as for class A in [forecasting §6](04-forecasting-engine.md#6-backtesting). Largest first, A goes up to 80 % of the total and B up to 95 %; the item-location that crosses a cut is in the class before it. Master data's price and cost are not used: they are optional, and do not compare with recorded values. An item-location without a value, in a history that has values, is C, and its `worth` is null.
- **XYZ** is by the coefficient of variation of the de-seasonalised demand over the run's window: X up to 0.5, Y up to 1.0. Only observed periods count, without the stockouts the run found. The season (the mean of each of its positions) is removed from two seasons of history on, and the deviation counts the degrees of freedom that takes. Without demand, or with fewer than 4 observed periods, the class is Z and `unmeasured` says why.
- **Grain.** Customers and channels are added up. Demand types record the same demand, so an item-location uses only the first it has of order, shipment, invoice and pos. Without locations in the grain, the segment is the item's.
- **Settings.** `GET` / `PUT /v1/inventory/segmentation-settings` hold the four limits and the matrix, per tenant. Each save is a new row of `inventory.segmentation_settings`, and a run uses the last one saved before it was registered, so a retry gives the same segments.

| Default service level | X | Y | Z |
|---|---|---|---|
| **A** | 98 % | 97 % | 95 % |
| **B** | 96 % | 95 % | 92 % |
| **C** | 92 % | 90 % | 85 % |

## 6. Replenishment suggestions (P2)

The `ReplenishmentWorkflow` runs after each plan publication and each inventory sync:

1. Project inventory per item-location per period: on hand + open supply − plan demand.
2. Where the projected inventory position falls below the policy's reorder level within the horizon, generate a **planned order** sized to the order-up-to level, rounded to MOQ and lot multiples, and offset by lead time.
3. For DRP, pass planned orders at downstream DCs up as dependent demand to the source location, then repeat there (single-level network in P2; MEIO in P3).
4. Each suggestion becomes a `Recommendation` with: quantity, release date, need date, reason ("projected stockout 2027-04-12 at DC Recife"), expected service impact and value.

Planners **accept, edit or reject** recommendations. Accepted ones are exported to the ERP ([integrations §4](03-integrations.md#4-outbound-integrations)). Rejections require a reason code, which feeds back into policy tuning.

## 7. Policy simulation

Before changing a policy, the planner can **simulate** it over history and over the forecast:

- **Historical replay:** replay the last 52 weeks with the proposed policy using actual demand. Output: service level achieved, average inventory, number of orders, stockout days.
- **Forward simulation:** Monte Carlo over the forecast distribution for the next N periods.

The simulator runs in Ray for large portfolios. It is the same code the optimizer uses, so simulation and recommendation never disagree.

## 8. Multi-echelon (P3)

For networks with central and regional stock, single-echelon policies double-buffer. MEIO allocates safety stock across echelons using the guaranteed-service model for tree networks, solved by dynamic programming over the network, and validated by simulation. Scope and algorithm choices will be refined in a dedicated design document before Phase 3.

## 9. Outputs and UI

| View | Content |
|---|---|
| Inventory health | Cover in periods, excess / obsolete value, stockout risk next N periods, by any hierarchy |
| Policy table | Current vs. recommended policy per item-location, with impact |
| Frontier | Investment vs. service across the portfolio |
| Recommendations inbox | Ranked by value at risk; bulk accept with filters |
| Projection chart | On hand, planned receipts, demand fan chart, safety stock band for a single item-location |
