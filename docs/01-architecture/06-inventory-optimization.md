# 06 · Inventory Optimization & Replenishment

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-29 |
| **Related** | [Forecasting engine §9](04-forecasting-engine.md#9-uncertainty-and-calibration) · [Planning engine](05-planning-engine.md) |

Inventory optimization is where a probabilistic forecast pays off in money. It is also the clearest functional gap in the leading Brazilian competitor's published offer ([competitive analysis](../00-product/competitive-analysis.md)). We ship it in the MVP.

---

## 1. Scope by phase

| Phase | Capability |
|---|---|
| P1 | Inventory health (cover, excess, risk of stockout); ABC / XYZ segmentation; **service-level-driven safety stock and reorder points** per item-location; policy recommendations |
| P2 | **Replenishment suggestions** (purchase and transfer orders) with MOQ, lot multiples, lead-time variability, shelf life; **DRP** across a network of up to 5 levels (plants, central and regional DCs, stores); policy simulation |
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

**Implemented: safety stock and reorder points** (`horizon.ml.safety_stock`, `inventory.api`, #33). After its segments, every forecast run stores the table `inventory_policies`: a row per item-location with its order-up-to level, safety stock and reorder point, and every number they came from. The run's output manifest covers it. It is loaded into ClickHouse with the run's other projections, and `GET /v1/forecast-runs/{run_id}/inventory-policies` answers from there ([API design](09-api-design.md); #455).

- **What a tenant sets.** `PUT /v1/inventory/policies` gives item-locations their own lead time, its standard deviation, review period and service level, and `PUT /v1/inventory/policy-defaults` the first three for the ones without. Each save is audited, is kept as new rows of `inventory.policies`, and counts from the next run registered. A row says where each value came from (`*_basis`).
- **From a file.** The master dataset `item_locations` ([data platform §2.5](02-data-platform.md), #454) gives item-locations their lead time, its standard deviation and review period. Each of the three is taken on its own: from the item-location's own policy, then from its master data, then from the tenant's default. The bases are `item_location`, `master_data` and `default`. A run uses the last load before it was registered. Demand without locations has no item-location, so it takes the policy and the default only.
- **Without a value.** A service level is the segment's (§5), a review period is 7 days, and a lead time without a deviation is constant. Without a lead time there are no levels, and `uncomputed` is `no_lead_time`: none is assumed. It is `horizon_too_short` when P is longer than the forecast, and `no_forecast` for a series that has none.
- **The interval** starts with the first period forecast. A period partly inside it counts for its share of the mean and of the variance, as if its days were independent.
- **Smooth and erratic demand, and series without a class:** a gamma with the mean and variance of the sum. A period's deviation comes from its p10 to p90. A variable lead time adds (demand per day)² × its variance.
- **Intermittent and lumpy demand:** 10,000 paths. Each period keeps its p10, p50 and p90, joined by lines, flat below the p10 and with an exponential tail above the p90. The length of the tail, and if need be a lower curve between the p50 and the p90, make its mean the point forecast, unless that is below 0.3 × p10 + 0.6 × p50 + 0.1 × p90, the lowest mean these quantiles allow: the difference is then part of the safety stock. Demand in fewer than one period of ten, whose p90 is zero, still gets stock: all of it is in the tail. In a period partly inside the interval, the demand of an intermittent or lumpy series comes at one moment, which is inside or not, and series that are correlated tend to share it. The draws are fixed, so a retry gives the same levels. An item-location with more than 16 series takes the gamma, with the deviation of these draws: a sum of many series is smooth.
- **Simulated lead times** are drawn from a gamma until there is a receipt history. `horizon_too_short` looks at the mean lead time only: a draw longer than the forecast goes on at the forecast's average demand, so a very variable lead time needs a longer horizon to be exact.
- **Correlation** is measured on the errors of the backtest, between the periods of a forecast and between the series of an item-location, over all the series of a demand class. A class with fewer than 200 pairs of errors takes the value of all, and a negative correlation counts as zero. With too few pairs in all, and in a run that does not average models, there is none and they count as independent. Each has its `*_correlation_basis`, which says which it was. The class of an item-location is that of the series with most of its demand.
- **Levels.** The target is the cycle service level. Safety stock can be below zero, for very skewed demand at a low level. The reorder point is the expected demand over the lead time plus the safety stock; with a review period of 0 it is the `s` of (s, Q).
- **Not yet:** fill-rate targets, (s, S), and make-to-order. Lot sizes count when a purchase is suggested (§6), not in the levels.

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
3. For DRP, pass planned orders at downstream locations up as dependent demand to the source location, then repeat there, level by level (MEIO in P3).
4. Each suggestion becomes a `Recommendation` with: quantity, release date, need date, reason ("projected stockout 2027-04-12 at DC Recife"), expected service impact and value.

Planners **accept, edit or reject** recommendations. Accepted ones are exported to the ERP ([integrations §4](03-integrations.md#4-outbound-integrations)). Rejections require a reason code, which feeds back into policy tuning.

**Implemented: purchase suggestions** in the API (`inventory.application.calculate`, #46) and on the web app's `/purchases` (#552, [frontend §2](10-frontend.md#2-application-structure)). A calculation starts by itself (#553, below), or when a supply planner asks the API for one; the screen does not ask for one.

- **From what.** A published plan, or one frozen since; the levels of the run it is built on (§4); the newest stock balances. Purchases follow the number the company agreed on. MOQ and lot multiple come from the dataset `item_locations`, as they are when the calculation starts. A plan without locations is refused (`plan_without_locations`), and so are balances that are old by the rule of §9 (`inventory_balances_old`).
- **Quantity.** Days count from `t`, the day of the calculation in UTC. `D(a, b)` is the plan's demand between two days, `L` the lead time, `R` the review period, and `E`, `SS` and `S` the run's expected demand over both, safety stock and order-up-to level:
  1. The run's levels are scaled to the plan: `k = D(t, t+L+R) / E`, the level `S' = D(t, t+L+R) + k × SS`, which is `k × S`, and the reorder point `s' = D(t, t+L) + k × SS`. For the safety stock `k` is at most 3, and 1 where the run expects no demand: an item forecast close to zero and planned at 100 would get thousands otherwise. The shape of the uncertainty stays the run's, with its variable lead time.
  2. The position is on hand less allocated and blocked, plus in transit, on order and what was accepted here, less the plan's demand since the balance's day.
  3. What is needed is `S'` less the position. If that is above zero, the quantity is the larger of it and the MOQ, rounded up to whole lots, or to a whole unit without a lot multiple.
- **Why (R, S) and not a trigger at the reorder point.** An order at this review has to last until what the next one brings: `position − D(t, t+R) < D(t+R, t+L+R) + k × SS` is the same as `position < S'`. An item-location with a purchase accepted less than `R` days ago gets no other, unless it is below `s'`.
- **Example.** A plan of 70 a week on a forecast of 63, `L` 10, `R` 7, `E` 153, `SS` 34, `S` 187; a balance of 3 days ago with 120 on hand, 15 allocated, 5 blocked, 40 in transit and 20 on order. Then `k` is 1.1111, `S'` 207.78, `s'` 137.78 and the position 130, so 77.78 are needed: 96 with a MOQ of 50 and lots of 24, and 120 with a MOQ of 100.
- **What Horizon ordered** counts from its acceptance until the ERP shows it. Where the file has `on_order`, that is until a balance of a later day than the release. Where it has not, until one of the expected receipt or later. A tenant whose `in_transit` has all that is on order sends `on_order` as 0; otherwise a released purchase counts twice until its receipt, and the next one comes late.
- **No suggestion** for an item-location without a balance (it is not taken as zero), without levels, or whose item is no longer sold. A calculation says how many there are of each reason.
- **States.** `proposed`, `accepted`, `rejected`, `exported`; a proposal of a calculation that is no longer the newest is `expired`. A rejection has a reason code. Acceptances and rejections can be taken back until the release. What was accepted while a calculation ran is taken out of it before it completes, and an acceptance taken back meanwhile makes it start again.
- **Two people at once.** A decision names the revision it saw of each suggestion, up to 500, and changes all or none: `recommendation_changed` names those that are not as they were, as they are now. Decisions, releases and the end of a calculation follow one another, by a lock of the tenant.
- **Release.** `POST /v1/purchase-releases` gives accepted suggestions to a release, up to 50,000, for good: a suggestion has one release, and the database refuses to change it afterwards. The ERP's own process imports its lines, from the API or as a file ([integrations §4](03-integrations.md#4-outbound-integrations)).
- **Audit.** Each calculation, change, decision and release is an event. The log keeps no quantity; the suggestion has the calculated one and the planner's.
- **Kept.** Proposals nobody decided on go with the second calculation after theirs. The others stay until the tenant is erased. A calculation names its plan, run and balances, and does not hold them: a suggestion has the numbers it came from, so it stays whole when retention deletes those.
- **By itself** ([#553](https://github.com/VoryxalSoftworks/project-horizon/issues/553)). Two events want a calculation: a plan is published, or ClickHouse lists stock balances newer than those known. An event only marks the tenant (`inventory.replenishment_automation`) and makes its `replenishment-start` row of `core.due_work` due; the scheduler looks and starts at most one:
  - **After the last event.** 10 minutes without another one, or an hour after the first. So the files of one night and the publication of the morning give one calculation.
  - **Not while somebody decides.** A new calculation makes the open proposals expire. So it waits for 30 minutes without a decision or a release, up to 8 hours after the first event. Who only reads the list is not seen, and may find it changed.
  - **On which plan.** The one published last, frozen or not, of the scope of the last calculation that completed; the first one takes that of any scope. So a publication of another scope starts none.
  - **Only on something new.** None starts from the plan, the edits and the balances of the last one that completed, nor without a plan or balances. While one runs, the next waits for its end. A plan that is not loaded is tried again every 2 minutes for a day.
  - **Asking for one** never waits for any of this.
  - **The switch.** `PUT /v1/inventory/replenishment-settings` turns it off for the tenant (`recommendations.manage`, audited). It is on until then. Turned on again, it catches up.
- **Urgent ones are told.** A calculation that proposes a purchase below the reorder point, for an item-location that had none in the one before, tells the supply planners once, except who asked for it ([security §9.1](08-multi-tenancy-and-security.md#91-notifications)).
- **Not yet:** a notice of a calculation that failed, value and expected service impact, orders beyond the next review, suppliers and shelf life.

Measured on 2026-12-28 (UTC) on a shared PC, on 52 weeks of one series per item-location, half of which needed a purchase. The memory is the worker's, idle included:

| Step | 200,000 item-locations | 2,000,000 item-locations |
|---|---|---|
| A calculation | 7 to 8 s, 1.0 GB | 59 to 72 s, 1.2 GB |
| One that also deletes the oldest proposals | 9 s, for 100,000 | 99 s, for 1,000,000 |
| A page of the list | 0.03 s | 0.09 s |
| Accepting 500 | 1.7 s | 0.5 s |
| Releasing 50,000 | 1.8 s | 1.5 s |

A calculation reads the plan in blocks of about 5,000,000 numbers and adds its proposals 10,000 at a time. An attempt has 30 minutes. Three calculations of 1,000,000 proposals leave 1.6 GB in PostgreSQL. Finding what is newly urgent took 2.9 to 4.7 s between two calculations of 1,000,000 proposals each, all urgent and none new (2026-12-29, a runner of `ci`). It runs before the calculation takes the tenant's lock, so no decision waits for it.

**Implemented: transfers in a supply network, in the API** (`inventory.application.distribution`, #127). The tenant says which location supplies which. The calculation above then proposes a **transfer** for a location that another one supplies, and a purchase for the others. Without a network it proposes what it did before.

- **The network.** `PUT /v1/inventory/supply-network` saves it whole: up to 5,000 locations, each with the one that supplies it, or none when it buys from suppliers. At most 5 levels, no cycles, each location once (`invalid_supply_network`). Each save is a version that never changes, and names the one it was made from (`supply_network_conflict`). A calculation uses the last version when it starts, and keeps its number.
- **One source for each item and location.** Where an item differs from the network, the column `source_location_code` of `item_locations` wins: another location of the network, or the location's own code for "bought from a supplier". It counts once a network is saved. These exceptions can close a cycle for one item, make more than 5 levels, or name a location that the network does not have: such item-locations get nothing, and are counted as `supply_cycle` or `source_not_in_network`.
- **From the last level up.** With the names of the rule above, a location asks until day `h` for `ask(h) = D(t, t+h+L+R) + k × SS − position`, if that is above zero, in whole lots and not below its MOQ; `ask(0)` is what it needs now. A centre has to cover its own sales over its `L + R`, `ask(L + R)` of each location it supplies, and its safety stock. What its position lacks is a purchase, or a transfer from its own source, one level up. Its reorder point is the same over `L` alone.
- **Safety stock of a centre** is the square root of the sum of its own squared, and `(k × SS)² × (L + R of the centre) / (L + R of the location)` for each location it supplies. It takes them as independent. Buffers at two levels are more than the optimum (§8).
- **Times.** Lead time, review period, MOQ and lots are those of the item-location that receives. A centre without demand of its own is not in the run: its times are its policy's, then master data's, then the default's, as they are when the calculation starts.
- **A centre whose history is what it sends** to stores has to be saved with `sells_directly` false. Its demand and the stores' are the same goods, and it would buy them twice. Horizon cannot see this in the numbers.
- **Short stock.** A centre can send what it has on hand, less allocated and blocked, its own sales since the balance, and what was promised from it and its balance does not show. What is on its way to it cannot be sent. If more is asked for, each location is filled up to the same share of its order-up-to level, a centre's own customers as one more. Quantities go down to whole lots, and to nothing below the MOQ. What that leaves goes out one lot at a time, to the lowest share first, while a lot fits. A transfer that was cut (`limited_by`) does not start the pause of a review period.
- **Limits.** `shipping_limit` is the most that a location sends, and `supply_limit` the most that one gets from its source in the network, in 1 to 28 days. Transfers accepted in those days are taken off. The most urgent go first, over all items; each gets what still fits, in whole lots and not below its MOQ, or nothing (`over_capacity`). Stock that a limit holds back is not given to another location in the same calculation.
- **The unit of a limit** ([#576](https://github.com/VoryxalSoftworks/project-horizon/issues/576)). Each limit may name one, such as `KG`, `M3` or `PAL`. An item counts by 1 when that is its own unit; else by its row of the dataset `unit_conversions` from its unit to the limit's; else by the inverse of the row the other way. Rows are not chained. A transfer stays in the item's unit, in whole lots. A limit **without a unit**, as all those saved before, adds up the items' own units: that is right only for a tenant that counts everything in one, such as boxes.
- **No conversion is never zero.** An item that cannot be counted in the unit of a limit gets no transfer under it (`no_unit_conversion`). If a transfer accepted in the days of the limit cannot be counted, nobody knows what the limit leaves, so it gives nothing (`limit_not_countable`) until the conversion is loaded or the days pass. `GET /v1/replenishment-calculations/{id}/unconverted-items` names the items, for the last two calculations. A placeholder's unit is made up, so it counts as unknown.
- **Example.** Centre C supplies stores A and B. C has 90 on hand and 200 on order, `L` 14, `R` 7 and lots of 48.

| | A | B |
|---|---|---|
| Plan a day, `L`, `R`, safety stock, lot | 10, 2, 7, 20, 12 | 5, 2, 7, 12, 6 |
| Order-up-to level, position | 110, 30 | 57, 27 |
| Asks for now | 84 | 30 |
| The same share of each level, 88 %, in whole lots | 60 | 18 |
| 12 are left: too few for A's lot, two lots for B | **60** | **30** |
| If C may send only 70 more, A first: it is below its reorder point | 60 | 6 |
| Asks for within the 21 days of C | 300 | 138 |

  C has to cover 438 and a safety stock of 35.63. Its position is 290, so it needs 183.63 and buys 192.
- **Nothing twice.** An item-location has one source, so it gets a purchase or a transfer. A centre's position has the stock that it sends from. An accepted transfer counts for the receiver as an accepted purchase does, and is taken off the sender until a balance of a later day than its release. What is accepted while a calculation runs takes back the proposals that shared its stock, and those that no longer fit under its limit.
- **Missing data.** A centre without a balance sends nothing (`source_no_balance`) and buys nothing. A store without a balance or without a lead time gets nothing, and its demand still counts at its centre, as if its stock were at its level. A centre without a lead time buys nothing and sends what it has.
- **By itself.** A calculation that nobody asked for (#553) uses the network as any other, and a decision or a release of transfers holds the next one back too. A saved network starts none, like a saved policy: the next calculation uses it. Urgent transfers are not told: the notice is of purchases.
- **Decisions and releases** are those of purchases, with two differences. A transfer can be lowered and not raised, since the rest is given to others. A release has one kind: `POST /v1/transfer-releases` for transfers, whose lines also say where each leaves from.
- **Not yet:** the screen, a notice of urgent transfers, two limits of one route, two sources for an item-location, moving excess between stores, and calendars of departures.

Measured on 2026-12-28 (UTC) on a shared PC, on 52 weeks, with half of the item-locations short of stock, in three levels: a national centre, 4 regional ones and 20 stores. The memory is the worker's, 0.4 GB idle included:

| Item-locations | A calculation | Time | Memory | Proposals |
|---|---|---|---|---|
| 200,000 | Without a network | 12 s | 0.9 GB | 98,019 purchases |
| 200,000 | With it | 9 s | 1.1 GB | 4,000 purchases, 65,808 transfers |
| 200,000 | With it, and limits on every centre and route | 7 s | 1.0 GB | 4,000 purchases, 46,872 transfers |
| 2,000,000 | With it, and limits on every centre and route | 52 s | 1.4 GB | 40,000 purchases, 468,652 transfers |

The differences in time at 200,000 are the PC's: the network adds less than they vary. Only transfers that a limit touches are held until the last block: 658,116 in the last row. A page of 500 transfers took 0.09 s there, and accepting them 1.1 s.

What limits with a unit add was measured step by step on 2026-12-30 (UTC) on a shared PC, not in a whole calculation: 1.9 s to read the factors of 80,000 items in two units, from 480,000 versions, and 1.8 s instead of 0.6 s to read 400,000 accepted transfers item by item. Applying the limits to 658,116 transfers took 2 s with a unit and without one. When something was accepted while the calculation ran, taking back what no longer fits took 6 s for 480,000 proposals under the tenant's lock, with a unit and without one; only the limits that it touches are looked at.

## 7. Policy simulation

Before changing a policy, the planner can **simulate** it over history and over the forecast:

- **Historical replay:** the last 52 weeks with the proposed policy and actual demand. Output: service level achieved, average inventory, number of orders, stockout days.
- **Forward simulation** (not yet): Monte Carlo over the forecast distribution for the next N periods.

**Implemented: the replay in the API** (`ml.policy_replay`, `inventory.application.simulate`, #128; the screens are #564 ([frontend §2](10-frontend.md#2-application-structure)), the routes are in [API design §4](09-api-design.md#4-bulk-data-endpoints)). A planner names a completed run and one to three policies. Each says what it changes in the run's own policy: service levels by segment, lead time, its deviation, review period. The run's own is always there, as `current`. Nothing that the tenant set changes. It runs in one process on forecasting's compute queue, without Ray.

- **A day**, in this order: what arrives serves the demand that waits first; on a review day (every day for a review period of 0), an order brings the position (on hand, less waiting, plus on order) up to the level, with the MOQ and lots of §6; the day's demand is served, and what is not waits; the stock left is counted. Demand that waits is what the levels of §4 assume. The demand of a week or month is spread evenly over its days.
- **Demand** is the recorded one, and in a stockout that the run found, its estimate ([forecasting engine](04-forecasting-engine.md)). A period without a record has no demand, and its days are not counted.
- **Levels** are worked out again every four weeks (every month for monthly data), only from what was known then: TSB forecasts each item-location, and the methods of §4 make the levels, with errors that share nothing. A level sees neither later demand nor the stockouts that the run found later.
- **Lead times** that vary are drawn from a gamma, by the item-location's codes and the day of the order, to the nearest whole day; one that does not vary is rounded up. So every policy meets the same delays, and a repeated simulation gives the same numbers, also in a narrower scope.
- **Run-in.** Each item-location starts one lead time and review period (the longest of the policies) before the 52 weeks, with its level in stock and nothing on order. These days are not counted.
- **Measures**, for all item-locations and for each segment, with the difference to `current`:

| Measure | What it is |
|---|---|
| `cycle_service_level` | Share of the cycles between two receipts without demand left waiting: what a service level of §4 asks for |
| `fill_rate` | Share of the demand, at unit cost, served on its day |
| `average_inventory_value` | Stock at the end of each day at unit cost, on average |
| `orders`, `stockout_days` | Orders placed, and days that ended with demand waiting, added up |

- **Left out**, for all the policies alike and with the count of each reason: `no_lead_time`, `interval_too_long` (over 365 days), `short_history` (under 26 weeks before the run-in), `no_demand`. Item-locations without a unit cost are `unpriced`: they count for service cycles, orders and days out of stock only.
- **What the numbers are for.** They compare policies on the same demand. They do not promise a service level: the replay forecasts more simply than a run does.
- **Same every time.** The run and its history never change, and costs, MOQs and lots are read as of the request. An attempt that was lost starts again. One simulation runs at a time per tenant.
- **Not yet:** the forward simulation, policies suggested by the optimizer (§5), and lost sales instead of waiting demand.

**Example.** Demand of 10 a day for 28 days, a lead time of 3 days, a review every 7, a cost of 2.00 and a level that stays the same. An order goes out on days 7, 14 and 21:

| Level | MOQ, lot | Each order | Served late | Fill rate | Cycles without waiting | Average stock | Its value |
|---|---|---|---|---|---|---|---|
| 100 | none | 70 | 0 | 100 % | 3 of 3 | 37.50 | 75.00 |
| 90 | none | 70 | 30 | 89.3 % | 0 of 3 | 28.57 | 57.14 |
| 90 | 50, 24 | 72 | 24 | 91.4 % | 0 of 3 | 30.71 | 61.43 |

Measured on 2026-12-28 (UTC) on a shared PC with a busy processor: the replay of the current policy and three others, with 60 % intermittent items and a lead time of its own for each. Reading the run and its history is not in it. The memory is of the process, its test data included:

| History | 10,000 item-locations | 50,000 item-locations |
|---|---|---|
| 156 weeks | 2.5 min, 0.4 GB | 9 min, 0.5 GB |
| 730 days | 3 min, 0.7 GB | 13 min, 1.0 GB |

An attempt has 30 minutes, so a simulation takes up to 50,000 item-locations (`simulation_too_large`): a larger tenant compares by segment or location. They are replayed 5,000 at a time.

## 8. Multi-echelon (P3)

For networks with central and regional stock, single-echelon policies double-buffer. MEIO allocates safety stock across echelons using the guaranteed-service model for tree networks, solved by dynamic programming over the network, and validated by simulation. Scope and algorithm choices will be refined in a dedicated design document before Phase 3.

## 9. Outputs and UI

| View | Content |
|---|---|
| Inventory health | Cover in days, excess / obsolete value, stockout risk next N periods, by any hierarchy |
| Policy table | Current vs. recommended policy per item-location, with impact |
| Frontier | Investment vs. service across the portfolio |
| Recommendations inbox | Ranked by value at risk; bulk accept with filters |
| Projection chart | On hand, planned receipts, demand fan chart, safety stock band for a single item-location |

**Implemented: inventory health in the API** (`forecasting.application.inventory_health`, #489; the [screen](10-frontend.md#2-application-structure) is #112). It compares the levels of a forecast run (§4) with the newest stock balances, which have a projection of their own ([data platform §4](02-data-platform.md#4-serving-store-clickhouse)). ClickHouse works the states out when they are asked for, so new balances count at once, without a new run.

- **Available** is on hand less allocated and blocked. The **position** is available plus in transit and on order (`on_order`, #46). A column that the file does not have counts as zero. A tenant whose file has neither column sees what is already on order as at risk.
- **Coverage** is available over the expected demand per day, in days, so that it reads the same for daily, weekly and monthly data. The demand is the one over the lead time and the review period, so an item-location without a lead time has no coverage.
- **States.** Each item-location has the first that applies:

| State | When |
|---|---|
| `no_balance` | The balances do not have it. Some ERPs leave out items without stock, so it can mean "none left" |
| `no_levels` | The run has no levels for it, and `uncomputed` says why. `not_in_run`: it has stock, and the run does not have it |
| `out_of_stock` | Nothing is available, and demand is expected |
| `at_risk` | The position is below the reorder point |
| `excess` | The position is above the order-up-to level |
| `healthy` | Anything else |

- **No threshold of their own.** With a periodic review the position is expected to move between the reorder point and the order-up-to level, and both come from the tenant's service level and lead time.
- **Groups**, by segment or by location, have a count of each state and the median coverage. Quantities are not added up: items have different units.
- **Lists** put the worst first: out of stock, at risk, excess, then the others. Within a state, those that lack the most days of demand, or have the most too many, come first. Excess without expected demand comes before any other excess.
- **Allocated stock** is taken off because it is promised to customers. When the history is by invoice, the forecast has that demand too, so a little more is at risk.
- **A run without locations** is compared with the stock of all locations of each item.
- **Old balances** are still used, and the answer says so: `old` is true once a period of their grain and 7 days went by since their day.
- **Not yet:** the value of the excess, and stock projected by period.

Measured on 2026-12-26 (UTC) on a shared PC, with 2 GiB for ClickHouse, as the tenant's reader (medians of 5, and the memory of the largest):

| Read | 200,000 item-locations | 2,000,000 item-locations |
|---|---|---|
| Groups by segment | 0.16 s, 16 MB | 1.18 s, 152 MB |
| Groups by location | 0.20 s, 15 MB | 1.22 s, 147 MB |
| A page of the list | 0.29 s, 14 MB | 1.39 s, 140 MB |
| A later page | 0.30 s, 15 MB | 1.78 s, 140 MB |
| A page of one location | 0.08 s | 0.51 s, 27 MB |
| One item | 0.02 s | 0.02 s, 11 MB |

A read takes a row per item-location from each of the two tables, in their common order. Of 20 lists of 2,000,000 at once, 12 found no memory left on that server and answered `503 serving_busy`. The balances of 2,000,000 take 18 MiB, and ClickHouse took them in 0.7 s, without the download from the lake.
