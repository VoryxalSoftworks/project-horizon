# 07 · AI Copilot

| | |
|---|---|
| **Status** | Accepted (build starts Phase 2) |
| **Last reviewed** | 2026-12-09 |
| **Related** | [ADR-0013](../02-adr/0013-copilot-semantic-layer.md) · [Security](08-multi-tenancy-and-security.md) · [Forecasting §11](04-forecasting-engine.md#11-explainability) |

The copilot is a conversational assistant that **analyses, explains and drafts**, using the tenant's own planning data through a governed interface. Competitors already sell AI agents, so this is table stakes. We differentiate on **trustworthiness**: every answer is grounded in data the user is allowed to see, every number cites its source query, and nothing changes in a plan without explicit confirmation.

---

## 1. Use cases

| # | User asks… | Copilot does… | Phase |
|---|---|---|---|
| 1 | "Why did the forecast for Category Snacks in the Northeast go up 12 % versus last month?" | Calls the explanation endpoints (run diff, drivers, events), summarises with figures and links | P2 |
| 2 | "Which A items are at risk of stockout in the next 6 weeks?" | Queries inventory projections via the semantic layer; returns a ranked table | P2 |
| 3 | "How accurate was sales input last quarter, by region?" | Queries FVA facts; explains the result | P2 |
| 4 | "Prepare the executive S&OP summary for this cycle." | Gathers gaps, decisions, scenarios and KPIs; drafts a deck / document for the S&OP lead to edit | P2 |
| 5 | "Raise April for Customer X by 8 % because of the new contract." | Drafts the adjustment, shows the preview (scope, leaves affected, delta) and applies it **only after the user confirms** | P2 |
| 6 | "Every Monday, send me the top 10 forecast changes on WhatsApp." | Creates a scheduled routine (Temporal schedule) with the user's own permissions | P3 |
| 7 | Meeting notes from a Teams S&OP meeting → decisions and tasks | Transcript in, decisions and tasks drafted, linked to the cycle, for the owner to confirm | P3 |

## 2. Architecture

```mermaid
flowchart TB
    U["User<br/>(web, Teams, WhatsApp, email)"] --> CH["Channel adapters"]
    CH --> ORC["Copilot orchestrator<br/>(copilot role)"]
    ORC --> GW["LLM gateway<br/>model routing, quotas,<br/>redaction, logging"]
    GW --> LLM["Anthropic Claude API"]
    ORC --> TOOLS["Tool layer<br/>(typed, permission-checked)"]
    TOOLS --> SEM["Semantic layer<br/>metrics & dimensions →<br/>compiled, tenant-scoped SQL"]
    TOOLS --> EXP["Explanation API"]
    TOOLS --> PLN["Planning API<br/>(draft adjustments only)"]
    TOOLS --> DOC["Document generator<br/>(deck, XLSX, summary)"]
    SEM --> CHS[("ClickHouse")]
    EXP --> CHS
    PLN --> PG[("PostgreSQL")]
    ORC --> MEM[("Conversation store<br/>PostgreSQL")]
```

### 2.1 Orchestrator

- An agent loop: the model receives the conversation, the user's context (tenant, role, data scope, current page / cycle) and a catalogue of **tools**. It calls tools, reads results and answers.
- **Model routing** through the gateway: a fast, low-cost model (Claude Haiku class) for intent routing, simple lookups and summarising tool output; a stronger model (Claude Sonnet class) for multi-step analysis and drafting. Model IDs are configuration, never hard-coded, so upgrades are a config change after the evaluation suite passes (§6).
- **Prompt caching** for the system prompt and tool catalogue (which are stable) to cut latency and cost.
- **Streaming** responses to the UI over the existing WebSocket.

### 2.2 Semantic layer (the key safety and quality control)

The LLM **never writes SQL**. It produces a structured query in a small JSON DSL against a **semantic model** of metrics and dimensions. The server validates it and compiles it to SQL:

```json
{
  "metric": ["wape", "bias"],
  "measure_layer": ["statistical", "sales_input", "consensus"],
  "dimensions": [{"hierarchy": "location", "level": "region"}],
  "filters": [{"hierarchy": "product", "level": "category", "in": ["Snacks"]}],
  "time": {"from": "2026-07", "to": "2026-09", "grain": "month", "lag": 1},
  "limit": 50
}
```

- Metrics are defined once (WAPE, bias, fill rate, cover, revenue, gap-to-budget…), with their exact SQL. The same definitions power dashboards, so the copilot and the UI never disagree.
- The compiler **injects** the tenant filter and the user's **data-scope filter** (RBAC). Neither can be expressed or removed by the model.
- Result sizes are capped. Large results are summarised by the tool (top-N plus totals) before reaching the model, which keeps bulk data out of prompts.
- Every answer stores the DSL queries it used, so the UI can show "how this number was computed" and open the same view in the grid.

**Implemented** (#135): the definitions and the query API, `POST /v1/metrics:query` ([API design §4](09-api-design.md#4-bulk-data-endpoints)), in the `copilot` module. The JSON above is the target; today's request is flatter.

- **Definitions.** [`packages/semantic-model/v1.yaml`](../../packages/semantic-model/README.md) names the source, the column, how it adds up, the unit and the permission of each metric, and the column of each dimension. They hold no SQL text: the module has the sources and puts the SQL together from fixed pieces. The API reads the files when it starts, and does not start when one is invalid.
- **Versions.** A query names the version it was written for. A released name keeps its meaning, which a test checks against `frozen.json`; any change but a new name is a new version, served next to the old one.
- **Version 1** has what the projections hold:

  | Source | Metrics | Dimensions | Data |
  |---|---|---|---|
  | Forecast | `forecast_quantity` | item, location, customer, channel, demand type, period | The published run of the `default` scope, or the run named |
  | Demand | `demand_quantity`, `demand_value` | the same | The snapshot that run was made from |
  | Stock | `stock_on_hand`, `stock_in_transit`, `stock_on_order` | item, location | The newest balances |
  | Plan | `plan_quantity`, `plan_forecast_quantity` | as the forecast, and `product_level_2` to `product_level_8`, the same for `location`, `customer` and `channel` | The plan version named, in any state, or the one of the `default` scope that was published last |

- **Plans** (#563). `plan_quantity` is the plan with its edits, `consensus` in the grid, and `plan_forecast_quantity` the forecast it was built on. The `planning` module reads both, from the grid's rows and with the grid's rules, so the two never disagree. The answer names the plan version, the last edit it includes (`edits_seq`) and whether later ones are still being applied (`edits_pending`).
- **Levels** have numbers, counted from the bottom, and not the tenant's names for them, which change between tenants and between versions of a tree. Level 1 is the item, location, customer or channel. A plan keeps the hierarchy versions it was made with, and says no to a level they lack. Series under no node of a level are in a row of their own, whose code is `null`. Only the plan has levels: a run or a snapshot is of no hierarchy version.
- **Tenant.** The query runs as the tenant's reader, whose row policy ClickHouse enforces, and the compiler adds the tenant of the caller's context to every table. A request has no field for a tenant.
- **Permissions.** The route needs `data.read`, and each metric the permission that its definition names.
- **Limits.** One source, 5 metrics, 4 dimensions and 1,000 rows a query, five years of periods, 50 million rows read, and the limits of the reader's profile. More rows to read than that is `422 metric_query_too_large`, before anything is read. A plan, and the forecast of a run that a plan is built on, are read by series and not by series and period, so 2 million series are 2 million rows. The forecast of any other run fits up to about 300,000 series × 104 weeks.
- **The user's data scope** (#562) is added by the compiler to every query, as the tenant is: a plan's numbers by the hierarchy versions of the plan, all others by the newest. A request cannot name it, and the client refuses a query without it.
- **Not yet:** the levels of the hierarchies for demand and stock; accuracy metrics, since ClickHouse holds errors without what was sold; the copilot's own ClickHouse user ([data platform §4.5](02-data-platform.md#45-workload-isolation)), so these queries share the reader's 20 at once with the grid.

### 2.3 Tools (initial catalogue)

| Tool | Kind | Notes |
|---|---|---|
| `query_metrics` | read | Semantic-layer DSL |
| `explain_forecast` | read | Run diff, decomposition, drivers for a scope |
| `list_exceptions` | read | Exceptions ranked by impact |
| `get_cycle_status` | read | S&OP stage, overdue tasks, open decisions |
| `simulate_policy` | read (compute) | Inventory policy simulation for a small scope |
| `draft_adjustment` | **write-draft** | Returns a preview; nothing is applied |
| `apply_adjustment` | **write** | Only callable with a `confirmation_token` that the UI issues when the user clicks *Confirm* on the preview |
| `create_document` | write (artifact) | Deck / XLSX / summary saved in the cycle's documents |
| `create_routine` | write | P3; routines run with the creator's permissions and can be revoked |

## 3. Guardrails

| Risk | Control |
|---|---|
| Cross-tenant leakage | Tool layer runs under the caller's tenant context and RLS; the semantic layer injects tenant and scope filters; there is no tool that accepts a tenant ID |
| Over-privileged actions | Tools are checked against the user's RBAC permissions, exactly as if the user clicked in the UI |
| Unconfirmed writes | Write tools need a confirmation token tied to the user, the draft and a 10-minute expiry |
| **Prompt injection through data** (for example an item description containing instructions) | Tool outputs are passed as clearly delimited data; the system prompt tells the model that data is never an instruction; write tools cannot be triggered without user confirmation anyway |
| Hallucinated numbers | The model is instructed to cite only numbers returned by tools; an output checker flags numbers in the answer that do not appear in tool results, and the UI marks unverified figures |
| Cost runaway | Per-tenant monthly quotas (from the subscription), per-conversation token caps, max tool calls per turn |
| Sensitive data to the LLM provider | Only aggregated, task-relevant data is sent; no bulk exports; personal data (user names, emails) replaced with pseudonymous IDs in prompts where not needed. The provider is contracted with zero data retention and no training on our data, and is listed as a sub-processor ([security §8](08-multi-tenancy-and-security.md#8-lgpd-and-privacy)) |

## 4. Channels

| Channel | Phase | Notes |
|---|---|---|
| Web (side panel in every page, aware of the current view) | P2 | Main channel |
| Email digests and replies | P2 (digests) / P3 (replies) | Inbound email verified (DKIM/SPF) and mapped to a user |
| Microsoft Teams bot | P3 | Azure Bot Service; tenant links its Microsoft 365 tenant; user identity through Entra ID |
| WhatsApp Business | P3 | Through the WhatsApp Business Platform. The phone number must be verified and linked to a user; short answers with links to the web app for detail; no write actions from WhatsApp in v1 |

## 5. Data and retention

- Conversations, tool calls and their results are stored in PostgreSQL (`copilot.*`) for 90 days by default (tenant-configurable), for user history, support and quality evaluation.
- Tenants can disable copilot entirely, or disable sending any data to the LLM provider (the copilot then answers only from deterministic templates: a reduced mode).

## 6. Quality evaluation

- An **evaluation suite** of 300+ question → expected-tool-call / expected-answer cases on synthetic tenants, run in CI for every prompt, tool or model change. Pass criteria: correct tool selection ≥ 95 %, numeric faithfulness 100 % on the suite, no policy violations.
- **Red-team suite** for prompt injection, scope escape and confirmation bypass attempts.
- Online feedback (thumbs up / down with reason) and weekly review of low-rated conversations (with tenant consent for content review).
