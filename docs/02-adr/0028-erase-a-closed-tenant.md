# ADR-0028: Erase a closed tenant store by store, and certify it a week later

| | |
|---|---|
| **Status** | Accepted, amended by [ADR-0029](0029-clear-addresses-in-a-sealed-log.md). Amends [ADR-0026](0026-close-a-tenant-before-erasing-it.md) |
| **Date** | 2026-12-26 |
| **Deciders** | Recorded in [#462](https://github.com/VoryxalSoftworks/project-horizon/issues/462) and [#121](https://github.com/VoryxalSoftworks/project-horizon/issues/121) |
| **Related** | [08 §4.3, §8](../01-architecture/08-multi-tenancy-and-security.md#8-lgpd-and-privacy) · [02 §6](../01-architecture/02-data-platform.md#6-data-lifecycle-and-retention) · [Tenant offboarding](../04-operations/tenant-offboarding.md) |

## Context

Many tables keep their rows until their tenant is erased, and nothing erased one. A deletion here is final, and it reaches four stores that no transaction covers. Only PostgreSQL stops a statement from reaching another tenant: row policies of ClickHouse do not limit deletes, and the lake knows prefixes only.

Some rows cannot go: the audit log is append-only and sealed, a month of it is one partition for all tenants, and the usage records are append-only too.

## Decision

1. **Three operator commands**: `tenant-erase-preview`, `tenant-erase` and `tenant-certify`. No route, no button, no automatic start. They run as `offboard_rt`, which holds no `DELETE`: it may execute functions that delete by rule.
2. **PostgreSQL decides.** The erasure begins only for the tenant whose id, slug, reference and closing match, after the date that the closing set, with no retention hold. Before each piece of another store goes, the database is asked again, so a hold stops an erasure under way.
3. **A check that cannot be made is a refusal.** An organization that is still enabled, a linked identity provider, an open workflow, a store that does not answer: nothing begins.
4. **What goes comes from the catalogs.** Every table with a `tenant_id`, in both databases, and everything under the tenant's prefix. A new table is erased with nothing to add. The ones that stay are listed in the database, with their reason in `horizon.core.retention`.
5. **Order:** workflows, ClickHouse, the lake, the identity provider, then PostgreSQL, which holds the record. Each step starts from what is there, so the same command goes on after a stop.
6. **One small function per store builds the delete**, from the `TenantContext`. ClickHouse uses the administrator that jobs already hold: a user made for it would have a password that every runtime could derive. The rows are also removed from the disk, not only marked.
7. **A certificate needs a week with nothing found.** That is as long as the lake keeps old versions and as a workflow lives. Anything found starts the week again. The certificate is locked in the audit bucket, and its hash is in the audit log.
8. **Kept:** the audit log, the usage records, the closing and the erasure, for 5 years, on the basis given in 08 §8. A monthly look deletes them when their time is over, and the tenant's row last.
9. **An account in no organization is named, not deleted.** Someone who left the tenant before may still have one. Nothing says that it was this tenant's to delete, so the command refuses until an operator answers with `user-delete`.
10. **No certificate while the audit log keeps addresses and browsers for longer than 6 months** ([#498](https://github.com/VoryxalSoftworks/project-horizon/issues/498)). The database looks for `audit.address_retention()`, which the migration that enforces the rule makes. It returns the period.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| A schema or a database per tenant, dropped whole | One statement | Every migration and query pays for it, for each tenant | The tenants share tables (08 §1) |
| Destroy the tenant's key and leave the data | At once | The lake is not encrypted under it yet (#396), and PostgreSQL and ClickHouse never were | It would claim what is not true |
| Delete the tenant's audit events | Less is kept | A `DELETE` on an append-only table, and a gap that the integrity check reports as tampering | It breaks the evidence |
| A policy or trigger that refuses writes for an erased tenant, on every table | Nothing arrives late | A check on every write of every tenant | The looks find what the closed access does not stop |
| Delete old versions of the lake directly | No wait for the lifecycle | An identity that can remove versions can remove what protects from a mistake | The week is needed anyway |

## Consequences

- **Positive:** what a customer is told is what was checked. A new table cannot be forgotten.
- **Negative:** about 23 days from the closing to the certificate. A leftover found on the last look misses the 30 days of 02 §6, so the runbook looks earlier too.
- **Negative:** in ClickHouse and the lake, one function each and its tests stand between a mistake and another tenant's data.
- **Negative:** the operator's Keycloak client may now read identity providers (`view-identity-providers`).
- **Follow-ups:** backups live 35 days at most, and the lake's copy in another region follows its deletions ([#119](https://github.com/VoryxalSoftworks/project-horizon/issues/119)).
