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
| Lead time and its variability | `ItemLocation` master data, refined with observed PO receipt history (actual vs. promised) when available |
| Review period | Policy parameter (for example weekly ordering) |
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

## 5. Service-level optimization

Choosing a target service level per item is itself a decision. Horizon proposes targets by segment:

- **Default:** a matrix by ABC × XYZ (for example AX 98 %, CZ 85 %), which the tenant can edit.
- **Optimized (P2):** for a tenant-level budget of inventory investment, maximise expected fill rate (or minimise expected lost margin) across items. This is a separable concave problem solved greedily by marginal value per unit of investment.
- **Efficient frontier chart:** inventory investment versus expected service for the whole portfolio, with the current position and the recommended position. This is the chart that convinces CFOs.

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
