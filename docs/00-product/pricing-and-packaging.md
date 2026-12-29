# Pricing & Packaging

| | |
|---|---|
| **Status** | Draft hypothesis, to be validated with design partners |
| **Last reviewed** | 2026-12-27 |
| **Related** | [Vision](vision.md) · [Competitive analysis](competitive-analysis.md) · [Multi-tenancy](../01-architecture/08-multi-tenancy-and-security.md) |

> All prices are **hypotheses** for discovery interviews. They are documented here because architecture depends on them: the value metric decides what the platform must meter, limit and report.

---

## 1. Principles

1. **Publish the price.** A buyer can estimate the annual cost on the website without talking to sales. This is a deliberate contrast with consulting-led competitors.
2. **Charge for planning scale, not for seats alone.** Value grows with the number of things planned. Seats are cheap so that sales, marketing and finance join the process.
3. **No implementation fee for standard connectors.** Onboarding is part of the subscription. Custom work goes through partners.
4. **Annual contracts in BRL** for Brazil (USD for other markets), paid monthly or yearly.

## 2. Value metric: active series

An **active series** is a unique combination of the tenant's *forecast level* keys (for example item × location, or item × location × customer) that had demand in the last 24 months or has an open forecast. It is counted as the **monthly peak**.

How the platform counts it (#113), on each UTC day D:
- The forecast levels are the grains of the scopes' **published** forecast runs. A tenant with no published run has no forecast level yet, so it has 0 active series.
- "Had demand" means a quantity above zero in a period from 24 months before D up to D, in the history the published run was made from.
- "An open forecast" means a period of a published run's forecast that has not ended by D.
- A series that both rules match, or that two scopes share, counts once. Series at two different grains are two series.
- The monthly peak is the largest daily record of the calendar month (UTC).

Why active series:
- It tracks the customer's planning complexity and our compute cost.
- It is easy to explain and to check in the product (Admin → Usage).
- It does not punish adding users.

**Planner seats** (users who can edit plans) are included per tier. **Contributor seats** (comment, add input in a restricted scope, approve) and **viewer seats** are unlimited.

How the platform counts planner seats (#319), once a day:
- A seat is an active member with a role that can edit a plan: demand planner or supply planner. Someone with both is one seat.
- Tenant admins and planning admins configure and edit no plan, so they take no seat. Neither do contributors, approvers and viewers, API keys, disabled members, and people invited who have not accepted.
- What a plan includes is compared with the month's largest daily count.

## 3. Tiers (hypothesis)

| | **Essencial** | **Profissional** | **Enterprise** |
|---|---|---|---|
| For | Teams leaving Excel | Companies running S&OP | Multi-business-unit groups |
| Active series included | 5,000 | 50,000 | 250,000+ |
| Planner seats included | 3 | 10 | 30+ |
| Forecasting & backtesting | ✅ | ✅ | ✅ |
| Demand planning & FVA | ✅ | ✅ | ✅ |
| Inventory policies | ✅ | ✅ | ✅ |
| Replenishment & DRP | — | ✅ | ✅ |
| S&OP workflow & scenarios | Demand review only | ✅ | ✅ |
| AI copilot | 100 questions / month | 1,000 questions / month | Custom |
| Connectors | File + 1 ERP | All standard | All + private connectors |
| SSO | ✅ | ✅ | ✅ + SCIM |
| Data retention of frozen forecasts | 2 years | 5 years | Custom |
| Support | Email, business hours | Priority, named CSM | 24×7 P1, TAM |
| Deployment | Pooled | Pooled | Pooled or dedicated |
| Indicative price | **R$ 4,900 / month** | **R$ 14,900 / month** | From **R$ 35,000 / month** |
| Overage | R$ 0.60 per extra active series / month, in blocks of 1,000 | R$ 0.25 | Negotiated |

## 4. Add-ons

| Add-on | Price model |
|---|---|
| Extra planner seat | Per seat / month |
| Copilot in Teams / WhatsApp (Phase 3) | Per tenant / month |
| Dedicated deployment (Phase 3) | Fixed fee / month + infrastructure at cost + margin |
| Daily demand sensing (Phase 3) | Per active daily series |
| Extended retention | Per TB / month |

## 5. What the platform must meter

These requirements feed the [metering design](../01-architecture/08-multi-tenancy-and-security.md#9-usage-metering-and-limits).

| Meter | Unit | Source of truth | Granularity |
|---|---|---|---|
| Active series | count (monthly peak) | Published forecast runs and their history, in ClickHouse | Daily record (UTC), append-only |
| Planner seats | count of users with an editing role (§2) | The list of members, in PostgreSQL | Daily record (UTC), append-only |
| Copilot questions | count of user-initiated conversation turns | Copilot service | Per event |
| Copilot tokens | input / output tokens | LLM gateway | Per event (cost control, not billed) |
| Compute minutes | core-minutes per workflow | Temporal + Ray metrics | Per run (cost control, not billed) |
| Storage | bytes in lake + ClickHouse; an estimate on the ClickHouse side, so not one to charge by | The lake's listing and ClickHouse's table sizes | Daily record (UTC), append-only |

**Limits are soft first.** At 80 % and again at 100 % of a limit, admins get a warning (once each a month). Storage has no limit in any plan. Hard blocks apply only to copilot questions and to new connector creation, and only past 100 %, so a warning always comes first. Nothing ever blocks running the existing forecast.

## 6. Partners

- **Referral partners** (S&OP consultancies): 20 % of first-year revenue.
- **Implementation partners**: certified; deliver custom integrations and process consulting, billed to the customer directly. Horizon provides sandbox tenants and partner training.
- Partners get a **partner console** (Phase 2) to manage the tenants they serve, with the customer's consent.

## 7. Billing operations

- Brazil: invoices in BRL with **NFS-e** (electronic service invoice) issued for every charge; payment by **boleto** or **Pix**, or card for small tiers. A Brazilian billing provider that issues NFS-e is required. The choice of provider is an open decision. Candidates are evaluated against: NFS-e coverage for our municipality, Pix / boleto support, API quality and reconciliation exports.
- Other markets: Stripe Billing in USD.
- Horizon owns the **subscription and usage model** internally (PostgreSQL `billing` module) and pushes invoice lines to the provider. The provider is a payment and invoicing rail, not the source of truth for entitlements.

How the platform calculates a month (#572). The prices are §3's until others are agreed with the customer:

| Part | Rule |
|---|---|
| Month | A calendar month in UTC, invoiced on the 1st of the next one, from the first month agreed with the customer |
| Plan's fee | By day. An upgrade counts from its day. A downgrade counts from the next month |
| Extra active series | The month's peak above the limit, in blocks of 1,000. A started block is charged whole, for the whole month. The limit is the largest one of the month |
| Extra planner seats | By day: the seats sold beyond the plan's, at the price agreed. Going over the limit charges nothing by itself |
| Customer who leaves | The last month is charged whole, as with a downgrade |
| Due date | 15 days after the invoice, or what was agreed |
| No price, no plan or no count of the month | The invoice waits for a person, without an amount |
