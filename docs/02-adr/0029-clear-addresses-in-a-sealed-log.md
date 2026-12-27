# ADR-0029: Clear addresses in a sealed audit log, and keep a proof of them

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0028](0028-erase-a-closed-tenant.md) |
| **Date** | 2026-12-27 |
| **Deciders** | Recorded in [#498](https://github.com/VoryxalSoftworks/project-horizon/issues/498) |
| **Related** | [08 §8, §10](../01-architecture/08-multi-tenancy-and-security.md#10-audit-log) · [02 §6](../01-architecture/02-data-platform.md#6-data-lifecycle-and-retention) · [Audit integrity](../04-operations/audit-integrity.md) |

## Context

An audit event is kept for 5 years, and the IP address and the browser in it for 6 months: the law obliges the 6 months and supports no longer period. But the log is append-only, each event's hash covered both columns, and the hashes are in digests that nobody can change for 5 years. Emptying the columns would look like tampering. Leaving the hash as it was would not remove the address either: with every other column known, all IPv4 addresses can be tried against it.

## Decision

1. **The hash covers a proof of the address, not the address.** The proof is a SHA-256 over a random salt of the event, the address and the browser. After 6 months the address, the browser and the salt go. The proof stays, so the hash can still be computed, and without the salt no guess can be checked.
2. **The database makes the salt and the proof** in an insert trigger, so no writer can leave them out or choose them. The check computes the proof with code of its own.
3. **One function clears**, `audit.clear_addresses`, for the bound tenant, by a period that is in the database. `audit_rt` may execute it. No role gains an `UPDATE`.
4. **The check goes by its own clock and the event's time.** It reads no record of what was cleared, which whoever alters the log could write too. An address that is gone before its time is a finding. After 6 months nothing tells who removed it, so the daily check reads each day again in the week before.
5. **Days sealed before are sealed a second time** in the new format, by the first seal after the change. The second seal takes only the events that still match the first one, and covers its digest.
6. **Old events lose their request and trace ids with the address.** Their locked digests hold a hash that covers all of these. The two ids are random unless the client sent its own, so without them no address can be tried against it.
7. **Clearing does not wait for the check.** The period of the law goes on while a finding is looked into. A hold of the tenant stops it.
8. **From the start of a tenant's erasure on, the scheduler clears its events** through `tenancy.look_at_erased`, with no workflow and no key. Its row of `core.due_work` is the one that an erasure leaves.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Leave the address out of the hash | Simple | A changed address would not be noticed for 6 months | It is evidence for as long as it is there |
| An HMAC with one key for all | No column more | The key stays, and whoever holds it can try every address | The address would not be gone |
| A key per event in the key service | The strongest separation | A call for each event written, and its price | A salt in the row does the same |
| A table of its own for addresses, dropped by month | Fast to delete | Two tables to write and read, a month shared by all tenants, and a hold of one would keep everybody's | The hold must keep one tenant's only |
| A record of each clearing that the check reads | Could name a clearing by hand after 6 months | Whoever can alter the log can write the record | It would prove nothing |
| Leave the old events as they are | No second seal | Their addresses could be guessed for 5 years | The rule is for every event |

## Consequences

- **Positive:** the log proves for 5 years what was done, and holds no address older than 6 months and a day.
- **Negative:** an address removed by hand after its 6 months, or against a hold, cannot be told from one cleared by the rule.
- **Negative:** of an event from before the change whose client chose both ids, whoever knows them can still try addresses against the locked digest, until it expires. No code can change that.
- **Negative:** a row has 64 bytes more for 6 months and 32 after, one more index, and is written twice.
- **Negative:** the old version of a cleared row stays on the disk until PostgreSQL vacuums the partition, which is set to happen after any change, and in backups for at most 35 days.
- **Negative:** an audit worker from before the change must not seal after the migration ([audit integrity §5](../04-operations/audit-integrity.md#5-deploying-api-0240)).
