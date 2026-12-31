# ADR-0016: Mint tenant context in few places; give each runtime least-privilege, tenant-bound credentials

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0004](0004-postgresql-system-of-record.md). Amended by [ADR-0021](0021-operator-tenant-context.md), [ADR-0024](0024-api-keys-as-a-second-credential.md), [ADR-0034](0034-support-access-approved-by-the-tenant.md) and [ADR-0036](0036-let-suppliers-in-through-a-door-of-their-own.md) |
| **Date** | 2026-12-10 |
| **Related** | [Security §4](../01-architecture/08-multi-tenancy-and-security.md#4-tenant-isolation) · [ADR-0013](0013-copilot-semantic-layer.md) |

## Context

The original design enforced isolation in two layers: an application filter and a database policy (PostgreSQL row-level security, ClickHouse row policies). A design review pointed out that **both layers read the same tenant value supplied by the application**. The second layer catches a *missing* filter, but if the application holds the *wrong* tenant context, both layers follow it. In ClickHouse, the custom setting used by the row policy could also be set by any client session, so it added little on its own.

## Decision

1. **Mint `TenantContext` in exactly three places**, each from a verified credential: the request middleware (verified access token), the ingestion gateway (verified agent certificate), and workers (a KMS-signed tenant grant bound to the workflow ID). No request field can set the tenant; all other code receives the context object and never builds one from a raw ID.
2. **Separate PostgreSQL roles for migrations and runtimes.** Only the migration job uses the owner role. Each runtime (`api`, `worker`, `copilot`, gateway) has its own role, is not a table owner, is `NOBYPASSRLS`, and has only the privileges its modules need. RLS is enabled and forced. Logins use IAM authentication per service account.
3. **Tenant-scoped ClickHouse identities.** Reads run as the tenant's own ClickHouse user, whose tenant setting is fixed by a `CONST` constraint and enforced by row policies; batch writers use separate insert-only users.
4. **Per-runtime cloud credentials**, with per-tenant KMS keys and per-job session policies.
5. **Extend cross-tenant tests** from API endpoints to background jobs, caches, export downloads, WebSocket subscriptions, webhooks, and credential tests.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Keep two filter layers driven by one app-supplied value | Does not defend against a wrong context, which is the most likely serious bug |
| Database per tenant | Strongest isolation, but operations cost grows with tenant count; kept as the dedicated-cell option for enterprise |
| Per-tenant PostgreSQL roles | Connection-pool fragmentation with hundreds of tenants; RLS with forced policies and minted context gives most of the benefit |

## Consequences

- Positive: a missing filter fails closed in every store; a wrong context can only come from three small, reviewed modules; a compromised runtime holds only its own permissions.
- Negative: more roles, users and secrets to provision and rotate (automated in tenant provisioning); a per-tenant ClickHouse connection pool in the query layer; the privilege matrix must be kept current and is checked nightly.
- Update (2026-12-13, #18): ClickHouse tenant passwords are derived by the key service (an HMAC of the user name and a version) instead of stored per tenant in a secrets store, and one HTTP connection pool serves every tenant, with the credentials on each request. Batch writers are per tenant (`t_{tenant}_batch`), and a check constraint keeps their inserts to their own tenant ([security §4.2](../01-architecture/08-multi-tenancy-and-security.md#42-isolation-layers-per-store)).
- Update (2026-12-13, #270): scheduled starts are issued by a scheduler process under the API's identity, from schedules stored with their tenant; `core.due_work`, a table of ids and times only, is the one tenant table read across tenants ([ADR-0020](0020-scheduled-tenant-starts.md)).
