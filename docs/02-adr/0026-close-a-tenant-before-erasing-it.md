# ADR-0026: Close a tenant and wait before erasing it

| | |
|---|---|
| **Status** | Accepted, amended by [ADR-0028](0028-erase-a-closed-tenant.md). Amends [ADR-0020](0020-scheduled-tenant-starts.md) and [ADR-0021](0021-operator-tenant-context.md) |
| **Date** | 2026-12-25 |
| **Deciders** | Recorded in [#121](https://github.com/VoryxalSoftworks/project-horizon/issues/121) and [#461](https://github.com/VoryxalSoftworks/project-horizon/issues/461) |
| **Related** | [08 §4.3, §8](../01-architecture/08-multi-tenancy-and-security.md#8-lgpd-and-privacy) · [02 §6](../01-architecture/02-data-platform.md#6-data-lifecycle-and-retention) · [Tenant offboarding](../04-operations/tenant-offboarding.md) |

## Context

A customer that leaves must have its data deleted within 30 days of the contract's end, with a certificate (02 §6). That deletion cannot be undone, and there was no way to end a tenant at all: `suspended` existed as a status and nothing checked it. A mistyped id, a request from the wrong person or a customer who comes back would each cost a company its data.

ADR-0021 lets operator commands act for a tenant and asks to be revisited when they change its data.

## Decision

1. **Two steps.** Closing a tenant ends its access and deletes nothing. Erasing it ([#462](https://github.com/VoryxalSoftworks/project-horizon/issues/462)) is possible 14 days later at the earliest. Until it starts, the closing can be undone.
2. **Operator commands only.** `admin tenant-close` and `admin tenant-reopen` take the tenant's id, its slug, which must match, and, to close, the id of the written request. No API route and no button does either. They run with a database role of their own, `offboard_rt`, which no running process holds.
3. **The database keeps the wait.** The role inserts a closing and may mark it reopened. Triggers write the times with the database's clock and move the tenant's status in the same statement, so no flag, clock or SQL of the role gives an earlier date, and no wait runs while the tenant is still open.
4. **Access is refused where it is already checked.** The identity provider's organization is disabled and its members' sessions end, so the last access token dies within 5 minutes. The read of an API key's record, and of a Bridge Agent's, finds nothing unless the tenant is active. Requests gain no query.
5. **Scheduled work waits.** Before each start the scheduler reads the tenant's status. A row of a tenant that is not active is put on hold for an hour (`core.due_work.held_until`) and keeps its due time. Every kind of work waits, also one added later, except the daily audit seal and check. Reopening ends the holds.
6. **Nothing is revoked.** Keys, agents, roles and schedules stay as they are, so reopening brings all of them back.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| One command that deletes at once | Simple | One mistake is final | The harm cannot be undone |
| The tenant's status checked on every request | One place for users, keys and agents | A read per request, or a cache that must be right | Sessions and token lifetimes already bound a user's access to 5 minutes |
| Give `api_rt` the closing | No new role | A compromised API pod could close or reopen any tenant whose id it knows | Wider reach for the most exposed process |
| Delete the tenant's rows of `core.due_work` | No new column | Reopening would have to rebuild them, kind by kind | Something would be forgotten |
| Postpone `due_at` | No new column | A schedule recognises its start by its due time, and the scheduler's lag would show days | Breaks what the column means |

## Consequences

- **Positive:** the irreversible step is behind a date nobody can move, and a wrong closing costs an outage, not data.
- **Negative:** a sixth database role to declare in each environment. The scheduler makes one more small read per start. Workflows already running when a tenant is closed finish. Events, mails and webhooks kept while it was closed go out when it is reopened.
- **Follow-ups:** erasure and the certificate (#462). Revisit the 14 days if a contract asks for a shorter deletion.
