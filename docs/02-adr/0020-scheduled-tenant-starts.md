# ADR-0020: Start scheduled tenant workflows from a scheduler under the API's identity

| | |
|---|---|
| **Status** | Accepted. Amended by [ADR-0026](0026-close-a-tenant-before-erasing-it.md) |
| **Date** | 2026-12-13 |
| **Deciders** | Maintainers |
| **Related** | [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) · [Security §4](../01-architecture/08-multi-tenancy-and-security.md#4-tenant-isolation) · [Forecasting §12.1](../01-architecture/04-forecasting-engine.md#121-run-identity-and-publication-contract) · [#270](https://github.com/VoryxalSoftworks/project-horizon/issues/270) |

## Context

A tenant's workflows start with a signed tenant grant: the API issues it for one workflow id, from a verified tenant context, and workers only verify it (ADR-0016). Some workflows must start on a schedule: a weekly forecast run, a daily purge. Two facts make that hard:

- A Temporal Schedule starts each run under an id it chooses, with an input fixed when the schedule is created. A grant names one id and lives at most 7 days, so a schedule cannot carry one.
- Finding which tenants have something due means reading across tenants. Every tenant table has forced row-level security, and no runtime role bypasses it.

## Decision

1. **Who issues the grant.** A `scheduler` process (`python -m horizon.entrypoints.scheduler`) starts due workflows. It runs the API's image under the API's identity: the api service account, the `api_rt` role, and the right to make grant MACs the API already has. No new principal can issue grants, and workers still only verify them.
2. **How a schedule is authorised.** A schedule is stored with its tenant, in a table under forced RLS. Only the API writes it, from a verified tenant context, behind a role check. At each start the scheduler enters the tenant's context and reads the schedule under RLS. A start is the schedule's own: its workflow id names the tenant, the schedule and the due time.
3. **How due work is found.** `core.due_work` lists what is due: `(tenant_id, kind, item_id, due_at, leased_until, attempts, held_until)`. It holds ids, times and a failure count only, never business values; new kinds name their items by opaque ids. It is the one tenant table without RLS, because it must be read across tenants, and the RLS guard lists it by name. The API writes a schedule's row in the same transaction as the schedule. The scheduler leases due rows of the kinds it starts with `FOR UPDATE SKIP LOCKED`, so replicas take disjoint rows, at most a few per tenant per tick, and starts them a few at a time. A start that fails is held back longer after each failure, up to a day. A start is also skipped when its due time is not one of the schedule's own, so a forged row cannot make extra runs. A row that names a schedule its tenant does not have starts nothing: RLS hides another tenant's schedule. This makes the scheduler a fourth place that creates a `TenantContext` ([security §4.1](../01-architecture/08-multi-tenancy-and-security.md#41-where-the-tenant-context-comes-from)), from a row only the API writes, checked against the tenant's own schedule. Other cross-tenant dispatch uses the same table, outbox delivery (#271) and purges (#186) among them, so no process scans every tenant.
4. **Each start.**
   - The workflow id is new for each due time, and the grant is issued for it, with the workflow's own budget as its TTL.
   - A start repeated after a crash meets Temporal's refusal of a running id and counts as done.
   - The next due time is the first one after now, so missed periods start once, not once per period.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Temporal Schedules | No scheduler to run | The input is fixed at creation, so no per-start grant; a long-lived grant breaks ADR-0016's bounded TTL | Grants could not stay per start |
| Workers issue grants for scheduled starts | No new process | A compromised worker could mint grants for any tenant | ADR-0016 keeps workers verify-only |
| A `BYPASSRLS` role, or a `SECURITY DEFINER` function over the schedules | No table without RLS | A role that reads every tenant's rows, or a function that does: forced RLS binds the owner too | Broader than a table of ids and times |
| A new principal for the scheduler | Separate audit trail | One more holder of the grant MAC right | Same rights as the API: no reason for a new one |

## Consequences

- **Positive:**
  - Scheduled starts get the same per-start, bounded grants as starts from the API.
  - Due work is found by an index, not by scanning tenants.
  - The same table serves the outbox dispatcher and purges.
- **Negative:**
  - One tenant table without RLS. Its columns are fixed by a test, so a business value cannot be added to it unnoticed. Its other guards (#280):
    - `api_rt` holds column privileges only: it reads every column, inserts the key and the due time, and updates the due time, the lease and the failure count. A row can never be moved to another tenant, kind or item.
    - Due times and leases are compared and computed with the database's clock, so a replica with a wrong clock neither takes rows early nor shortens or stretches a lease.
    - `tenant_id` references the tenant with `ON DELETE CASCADE`: a tenant's rows go with it, and a row for a tenant that does not exist cannot be written.
  - One more process to run, with the API's rights.
- **Follow-ups:**
  - The scheduled forecast run repeats the scope's published run, so a schedule holds no configuration. Changing a scope's configuration means publishing a run made with it.
  - #271 and #186 use `core.due_work`.
  - Revisit if Temporal Schedules can carry a per-start input from a callback.
