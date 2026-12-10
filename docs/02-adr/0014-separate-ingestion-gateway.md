# ADR-0014: Run the Bridge ingestion gateway as a separate service

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0002](0002-modular-monolith.md) |
| **Date** | 2026-12-10 |
| **Related** | [Integrations §3.3](../01-architecture/03-integrations.md#33-ingestion-gateway) · [Security §4](../01-architecture/08-multi-tenancy-and-security.md#4-tenant-isolation) |

## Context

A design review confirmed the modular monolith for the MVP ([ADR-0002](0002-modular-monolith.md)): planning, inventory and approvals change together and should stay together, while the API, workers and forecasting compute are deployed separately. The review also asked which single component, if any, deserves to be a separate service from day one.

Bridge Agents run inside customer ERP networks, on machines Horizon does not control. Their traffic has a different trust level from user traffic, a different authentication method (mTLS client certificates), and a very small, stable interface. If the code serving agents shared a process and credentials with the main API, a flaw reachable from an agent could reach planning data of every tenant.

## Decision

Deploy the agent-facing endpoints as a **separate ingestion gateway**:

- its own hostname and load balancer with mTLS verification, its own Kubernetes namespace and NetworkPolicy;
- its own least-privilege credentials (agent and batch tables in PostgreSQL, pre-signed uploads to `raw/`, starting ingestion workflows), and no access to ClickHouse, Redis or the `api` pods;
- no ability to sign job plans; plans are signed by the core platform with a key the gateway cannot use;
- code in the same monorepo, built into its own image, allowed to import only `horizon.core` and the ingestion module's public contracts.

Everything else stays in the monolith.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Agent endpoints inside `api` (the original design) | Shares the network entry, process and credentials with user-facing code; a larger blast radius for the least trusted traffic |
| Split forecasting into a service first | No security or ownership reason yet; its runtime is already isolated by Ray jobs. Extract it when it needs independent releases or a separate team. |
| Several microservices | The original reasons in ADR-0002 still hold for a 6 to 16 person team |

## Consequences

- Positive: the least trusted traffic lands on a small service with a small permission set; it can be scaled, patched and rolled back on its own; a compromise cannot sign new SQL for customer agents.
- Negative: one more deployable, pipeline and set of dashboards; contracts between the gateway and the ingestion module must be versioned.
- Revisit if the gateway starts to need data beyond agents and batches. That would be a sign its boundary is wrong.
