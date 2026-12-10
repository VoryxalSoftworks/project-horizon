# Competitive Analysis

| | |
|---|---|
| **Status** | Accepted. Review each quarter |
| **Last reviewed** | 2026-12-09 |
| **Sources** | Plannera public website (home, software, AI/ML Forecasting, Demand Planning and AI pages), read 2026-12-09. Vendor claims are reported as claims, not verified facts. |

---

## 1. Summary

**Plannera** is the reference competitor in Brazil. It is a 14-year-old S&OP specialist that sells **consulting, software and AI agents as one bundle**. It is strong in methodology, brand and enterprise logos. Its weak points are the ones that come with a consulting-led model: **opaque pricing, generic forecasting claims, implementation that depends on services, and several modules still marked "coming soon"**.

Horizon wins by being the **product-led, evidence-first** alternative: openly priced, quick to adopt, rigorous and transparent about accuracy, and strong exactly where Plannera is still filling gaps (probabilistic inventory optimization, named ERP connectors, a public API).

We do **not** try to out-consult Plannera. We partner with independent S&OP consultancies, so they get a strong tool without a competing consulting arm.

## 2. Plannera profile

### 2.1 Offer

| Area | What Plannera offers (as published) |
|---|---|
| Business model | Software + consulting + **GAIA** AI agents, sold together with a single-accountable-partner pitch |
| Platforms | **S&OP** (monthly planning) and **S&OE** (weekly / daily execution) |
| Module count | 21 modules, sold separately or in suites |
| Demand | AI/ML Forecasting, Demand Planning, Trade / Sell-out Planning, Demand Sensing (daily) |
| Supply & inventory | Purchase Planning, Inventory Planning, DRP, MRP, MPS, Scheduling; **Inventory Optimization: coming soon** |
| Commercial | Sales Intelligence, Market Intelligence, Portfolio Management, Order Management |
| Collaboration | CPFR; **VMI and Supplier Collaboration: coming soon** |
| Finance | **FP&A: coming soon** |
| AI agents (GAIA) | Agents that run analyses, track decisions, produce dashboards / decks / Excel files, run scheduled routines, take meeting minutes. Available in Teams, WhatsApp and email depending on tier. Launched in 2026. |
| Pricing | Not published; all quotes on request. GAIA tiers by seat bands (up to 3 / 10 / 50 users). |
| Integrations | No ERP named publicly; integration is scoped per project by their technical team |
| Market | Brazil, Portuguese-only site; offices in Rio de Janeiro and São Paulo; claims operations in more than 5 countries |
| Customers | Large corporates in CPG, pharma, energy, pulp & paper, utilities; claims 100+ projects |

### 2.2 Forecasting capabilities (as claimed)

- Statistical and machine-learning algorithms combined; **specific algorithms not named**.
- Automatic best-fit model selection per series, plus a manual mode.
- Causal variables: price, weather, market indicators, commercial calendar, events.
- Automatic outlier detection and treatment (promotions, strikes, stockouts).
- New-product forecasting by similarity to existing SKUs.
- Multi-level collaborative planning with automatic aggregation and disaggregation.
- Consensus Demand Review comparing statistical, sales, marketing and JBP views.
- Accuracy, bias and **FVA** tracked per step and per person.
- Event "building blocks" and an item prioritization index (risk of rupture, excess, margin, ABC/XYZ).

**Takeaway:** Plannera's *feature list* for demand planning is complete and modern. We do not win on checklist breadth in demand planning. We win on **depth, proof and speed**.

### 2.3 Strengths to respect

1. **Methodology and brand.** Strong S&OP thought leadership, a practitioner community, benchmark reports, and claimed first place in a 2025 Brazilian S&OP survey.
2. **Enterprise references.** Recognisable Brazilian and multinational logos.
3. **One accountable partner.** Attractive to buyers who want someone to "make S&OP happen".
4. **Breadth across planning and execution.** Many modules, including production planning.
5. **AI agents inside Teams and WhatsApp.** A good fit for how Brazilian teams actually work.

### 2.4 Weaknesses to exploit

| Weakness | Evidence | Horizon's response |
|---|---|---|
| Opaque pricing | No public prices, everything on request | **Public price list** with a self-serve calculator ([pricing](pricing-and-packaging.md)) |
| Forecasting is a black box | Algorithms not named; outcomes self-reported as ranges | **Glass-box forecasting**: model family per series, backtest scores, champion versus naive, frozen-forecast accuracy shown in the product ([forecasting engine](../01-architecture/04-forecasting-engine.md)) |
| Inventory optimization not shipped | Marked "coming soon" | **Probabilistic inventory optimization from v1** ([inventory](../01-architecture/06-inventory-optimization.md)) |
| Implementation depends on services | Integration scoped per project; consulting is central | **Named, packaged connectors** plus the Bridge Agent; target of 14 days to first forecast ([integrations](../01-architecture/03-integrations.md)) |
| No public API | None documented | **Public REST API, webhooks and data export** from v1 ([API](../01-architecture/09-api-design.md)) |
| Brazil-only reach | Portuguese-only site | PT-BR, ES-419 and EN from v1; multi-currency; multi-region-ready architecture |
| AI agents are new | GAIA launched in 2026 | Copilot built on a **governed semantic layer**; answers cite their data; no change without confirmation ([AI copilot](../01-architecture/07-ai-copilot.md)) |

## 3. Global and adjacent competitors

These vendors show up in larger deals or set buyer expectations. We do not target their core enterprise segment in year one.

| Vendor type | Examples | Where they are strong | Why ICP buyers hesitate |
|---|---|---|---|
| Enterprise planning suites | SAP IBP, Kinaxis, o9 Solutions, Blue Yonder | Breadth, scale, global references | Cost, implementation length, need for an integrator, weak fit for local ERPs |
| Inventory-focused SaaS | Netstock, Slimstock, ToolsGroup | Inventory and replenishment depth | Weaker S&OP workflow and collaboration; limited Brazilian presence |
| Quantitative / probabilistic specialists | Lokad | Probabilistic optimization rigour | Needs specialist staff on the vendor side; fewer self-serve UIs |
| ERP planning modules | TOTVS planning modules, SAP APO legacy | Already installed | Basic statistics, weak collaboration, hard to use |
| Spreadsheets + BI | Excel, Power BI | Flexible, familiar, "free" | No models, no versions, fragile, no accountability |

**The real incumbent is Excel.** Most ICP prospects have no planning tool at all. Our onboarding, Excel import/export and Excel add-in ([roadmap](roadmap.md), Phase 3) are built to replace the spreadsheet without forcing anyone to give it up on day one.

## 4. Feature comparison

Legend: ✅ available · 🟡 partial / planned · ❌ not offered · ❔ not public.
Horizon columns show the **planned** phase (P1 = MVP, see [roadmap](roadmap.md)).

| Capability | Plannera (published) | Horizon |
|---|---|---|
| Automatic statistical / ML forecasting | ✅ | ✅ P1 |
| Named algorithms and per-series model transparency | ❔ | ✅ P1 |
| Probabilistic forecasts (quantiles / intervals) | ❔ | ✅ P1 |
| Rolling-origin backtesting shown to the user | ❔ | ✅ P1 |
| Hierarchical reconciliation (MinT and similar) | ❔ (aggregation / disaggregation only) | ✅ P2 |
| Foundation time-series models (zero-shot) | ❔ | ✅ P1 for cold start and short history |
| Causal drivers (price, promotions, calendar, weather) | ✅ | 🟡 calendar + promotions P1; price / weather P2 |
| New product forecasting by similarity | ✅ | ✅ P2 |
| Collaborative multi-level demand planning | ✅ | ✅ P1 |
| FVA per stage and per person | ✅ | ✅ P1 |
| Demand sensing (daily) | ✅ | 🟡 P3 |
| Inventory policy optimization (service level → safety stock) | 🟡 coming soon | ✅ P1 |
| Multi-echelon inventory optimization | ❌ | 🟡 P3 |
| Replenishment / purchase suggestions | ✅ | ✅ P2 |
| DRP | ✅ | ✅ P2 |
| MRP / MPS / scheduling | ✅ | 🟡 rough-cut capacity P3; detailed scheduling out of scope |
| S&OP cycle workflow | ✅ | ✅ P1 (demand review), P2 (full cycle) |
| Scenario planning | ❔ | ✅ P2 |
| Financial plan (revenue, margin, working capital) | 🟡 FP&A coming soon | ✅ P2 (projection of plan values), P3 (budget reconciliation) |
| AI agent / copilot | ✅ GAIA | ✅ P2 (web), P3 (Teams / WhatsApp) |
| Named ERP connectors | ❔ | ✅ P1: TOTVS Protheus, SAP B1, generic SQL; P2: SAP S/4, Sankhya, Omie |
| Public API + webhooks | ❔ | ✅ P1 |
| Transparent pricing | ❌ | ✅ |
| Self-serve trial with sample data | ❌ | ✅ P2 |
| SSO / SCIM | ❔ | ✅ P1 SSO, P2 SCIM |
| Languages | PT-BR | PT-BR, ES-419, EN |

## 5. Positioning statements by audience

- **For the supply chain director:** "See a backtested forecast on your own data in two weeks, and know exactly how accurate it is before you commit."
- **For the CFO:** "A public price, an outcome you can measure every month, and inventory reduction tied to a service level you choose."
- **For IT:** "Documented connectors, an outbound-only agent, SSO, audit logs and data stored in Brazil."
- **For S&OP consultancies:** "Bring your methodology; we bring the platform. No competing consulting arm."

## 6. Risks and counter-moves

| Risk | Likelihood | Mitigation |
|---|---|---|
| Plannera publishes prices or a self-serve tier | Medium | Our edge is product depth and accuracy transparency, not only price. Keep investing in the forecasting engine and inventory optimization. |
| Plannera ships inventory optimization | High (announced) | Ship first; make it probabilistic (not days-of-cover rules), and show policy simulation backed by evidence. |
| Buyers want a consultant anyway | High in enterprise | Partner programme with certified consultancies and revenue share ([go-to-market in pricing doc](pricing-and-packaging.md#6-partners)). |
| Global suites discount aggressively in Brazil | Medium | Compete on time to value and local ERP depth; avoid long enterprise RFPs in year one. |
| GAIA-style agents become table stakes | High | Copilot in P2, built on a governed semantic layer; Teams / WhatsApp in P3. |
