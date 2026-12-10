# ADR-0013: Copilot queries through a semantic layer, never raw SQL

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-09 |
| **Related** | [AI copilot](../01-architecture/07-ai-copilot.md) · [Security §4](../01-architecture/08-multi-tenancy-and-security.md#4-tenant-isolation) |

## Context

The copilot must answer quantitative questions on planning data. Letting an LLM write SQL against multi-tenant stores creates risks: cross-tenant reads if a filter is missed, scope escapes, expensive queries, and numbers computed with definitions that differ from the dashboards'.

## Decision

The LLM interacts with data only through **typed tools**. Quantitative questions go through a **semantic layer**: a JSON DSL of metrics, dimensions, filters and time ranges. The server validates the request, injects the tenant and the user's data-scope filters, compiles it to SQL with parameter binding, enforces cost limits, and returns capped results. Metric definitions are shared with the dashboards. Write actions are drafts until the user confirms in the UI.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Text-to-SQL with a read-only role | Tenant and scope enforcement would rely on the model writing correct filters; inconsistent metric definitions |
| Retrieval over exported documents (RAG only) | Cannot answer aggregate questions accurately; stale |
| No copilot | Competitors ship AI agents; buyers expect one |

## Consequences

- Positive: isolation guaranteed by construction; answers consistent with the UI; every number traceable to a query; smaller, cheaper prompts.
- Negative: the copilot can only answer what the semantic model covers, so the model must grow with user needs (tracked from "unanswerable question" logs).
