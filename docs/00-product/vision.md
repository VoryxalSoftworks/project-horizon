# Product Vision & Positioning

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-09 |
| **Related** | [Competitive analysis](competitive-analysis.md) · [Roadmap](roadmap.md) · [Pricing](pricing-and-packaging.md) |

---

## 1. The problem

Mid-sized and large manufacturers and distributors in Brazil plan demand mostly in **Excel**, ERP planning modules they barely use, or heavy enterprise suites bought through a long consulting project. The results are familiar:

- **Forecasts are not trusted.** The statistical baseline is a moving average or last year plus X%. Sales then overwrites it with targets dressed up as forecasts. Nobody can say whether the final number beat a naive forecast.
- **Inventory is wrong both ways.** Stockouts on fast movers and excess on the long tail, because safety stock is a fixed number of days of cover and ignores how variable demand really is.
- **S&OP is a meeting, not a process.** Every month an analyst spends a week reconciling spreadsheets. The meeting argues about whose number is right, and the decisions are not recorded.
- **Tools are slow to adopt.** Enterprise planning suites take 6 to 18 months to implement and need consultants to run. Simple tools cannot handle hierarchies, promotions or intermittent demand.

## 2. Our answer

**Horizon is a planning platform that measures its own accuracy, gives a trustworthy forecast in weeks rather than quarters, and turns the S&OP cycle into a workflow the software runs.**

Five convictions drive the product:

1. **Accuracy is a product feature, not a sales claim.** Every forecast is backtested. Every published plan is frozen and later compared with actuals. Every human adjustment is scored against the statistical baseline (Forecast Value Added). Customers see these numbers in the product.
2. **Uncertainty is information.** We forecast distributions (quantiles), not single numbers. Inventory policies, scenario ranges and risk alerts are all taken from that uncertainty.
3. **Time to value beats breadth.** A customer should see a backtested forecast on their own data within **14 days** of signing, and run their first S&OP cycle in the product within **60 days**.
4. **Self-serve first, consulting optional.** The product must be usable without a consultant in the room. Partners add value on top; they are not a prerequisite.
5. **Built for Brazil, ready for the world.** Portuguese first, Brazilian ERPs and calendars natively, LGPD by design, and an architecture that extends to LatAm and beyond without a rewrite.

## 3. Who we serve

### 3.1 Ideal customer profile (ICP)

| Attribute | Primary ICP | Secondary ICP |
|---|---|---|
| Industry | CPG / food & beverage, cosmetics, pharma distribution, auto parts, building materials, agro inputs, industrial distribution | Retail chains, MRO-heavy utilities |
| Revenue | R$ 100 M to R$ 3 B per year | > R$ 3 B (enterprise, through a partner) |
| Planning scale | 1,000 to 200,000 active SKU-location combinations | up to ~2 M |
| ERP | TOTVS Protheus / RM / Datasul, SAP ECC / S/4HANA / Business One, Sankhya, Oracle, Omie | Any, through files or the Bridge Agent |
| Current tooling | Excel + ERP; or a legacy planning tool they want to leave | An enterprise suite that feels too expensive for what they use |
| Planning team | 1 to 15 demand / supply planners | Larger teams across business units |

The **primary ICP is deliberately below the enterprise logos** that Plannera and global suites chase. These companies feel the pain sharply, buy faster, and are poorly served by consulting-led sales.

### 3.2 Personas

| Persona | Role | Jobs to be done | What they need from Horizon |
|---|---|---|---|
| **Paula, Demand Planner** | Owns the forecast for a portfolio | Clean the history, review exceptions, adjust for events, publish the forecast | A fast grid, clear exception lists, explanations of why the model predicts what it does, and less manual reconciliation |
| **Ricardo, Supply / Inventory Planner** | Owns stock and purchasing | Set stock targets, launch purchase orders, avoid stockouts | Policies per item, buy suggestions he can trust, a clear "what if" on service level versus capital |
| **Camila, Sales / KAM** | Owns customer relationships | Add market knowledge (promotions, new contracts, lost accounts) | A simple way to give input per customer or channel, without learning a planning tool |
| **Fernando, S&OP Lead / Supply Chain Director** | Runs the monthly cycle | Get consensus, escalate gaps, present to executives | A workflow with stages, deadlines and owners; gap analysis; an executive deck generated from the plan |
| **Ana, CFO / Executive** | Approves the plan | Revenue, margin and working capital outlook | A plan in money terms, scenarios, and the reasons behind changes from last month |
| **Marcos, IT / Data** | Connects systems | Integrate the ERP safely, manage access | Documented connectors, SSO, audit logs, no inbound firewall holes |

## 4. Value proposition

> **For** supply chain teams at mid-sized and large manufacturers and distributors **who** plan demand and inventory in spreadsheets or in tools they cannot keep up with, **Horizon is** a planning platform that **delivers a measurably better forecast within weeks and runs the S&OP cycle end to end**. **Unlike** consulting-led planning suites, **Horizon** shows its own accuracy in the product, prices transparently, and can be adopted without a long implementation project.

### 4.1 Outcomes we commit to measuring

| Outcome | Metric | How Horizon measures it |
|---|---|---|
| Better forecasts | WAPE and bias at lag 1 to 3 versus the customer's previous method and versus a naive forecast | Frozen forecast snapshots compared with actuals, per cycle ([forecasting engine §9](../01-architecture/04-forecasting-engine.md)) |
| Less inventory, same or better service | Inventory value, fill rate, stockout days | Inventory snapshots and policy simulation ([inventory §7](../01-architecture/06-inventory-optimization.md)) |
| Less planner effort | Hours per cycle; share of series that need no touch | Product analytics, exception counts |
| Better decisions | FVA per stage and per person | Event-sourced adjustment log ([planning engine §6](../01-architecture/05-planning-engine.md)) |

## 5. Product principles

These principles settle product arguments. When two good ideas conflict, the principle higher in the list wins.

1. **Never lose the planner's work.** Every edit is versioned, attributable and reversible.
2. **Show the evidence.** Every number the system produces can be traced to its inputs, its model and its accuracy record.
3. **Exceptions, not rows.** The default view is "what needs your attention", ranked by business impact, not a 50,000-row grid.
4. **Fast enough to think with.** Grid interactions feel instant (p95 < 300 ms); adjustments spread through the hierarchy in seconds, not overnight.
5. **Opinionated defaults, open configuration.** It works well out of the box; experts can override models, hierarchies and policies.
6. **AI proposes, humans decide.** The copilot can analyse and draft anything, but it changes a plan only after explicit user confirmation.

## 6. What we will *not* build (for now)

Saying no keeps us fast. These are out of scope until the [roadmap](roadmap.md) says otherwise:

- Detailed production scheduling (finite-capacity sequencing at the machine level).
- Transport and route planning.
- A general-purpose BI tool. We export to BI tools; we do not replace them.
- Running consulting services ourselves. We enable partners instead.
- On-premise deployment of the full platform. The *Bridge Agent* runs on premises; the platform does not.

## 7. Success metrics for the company

| Horizon | Metric | Target |
|---|---|---|
| Activation | Days from contract to first backtested forecast | ≤ 14 |
| Activation | Days from contract to first S&OP cycle in the product | ≤ 60 |
| Value | Median WAPE improvement versus the customer's baseline after 3 cycles | ≥ 15 % relative |
| Retention | Gross revenue retention | ≥ 92 % |
| Efficiency | Gross margin | ≥ 75 % |
| Engagement | Weekly active planners / licensed planners | ≥ 70 % |
