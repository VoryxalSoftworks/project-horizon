# Tenant offboarding

| | |
|---|---|
| **Status** | Accepted. Erasure is not built yet ([#462](https://github.com/VoryxalSoftworks/project-horizon/issues/462)) |
| **Last reviewed** | 2026-12-25 |
| **Related** | [ADR-0026](../02-adr/0026-close-a-tenant-before-erasing-it.md) · [Security §8](../01-architecture/08-multi-tenancy-and-security.md#8-lgpd-and-privacy) · [Data lifecycle](../01-architecture/02-data-platform.md#6-data-lifecycle-and-retention) |

---

## 1. Timeline

| Day | What happens | Can it be undone? |
|---|---|---|
| 0 (contract end) | `tenant-close`: access ends, nothing is deleted | Yes, with `tenant-reopen` |
| 14 or later | Erasure may start (#462) | No, once it starts |
| By 30 | Certificate of deletion | — |

## 2. Before closing

1. There is a written request, and the person who sent it may end the contract. Check with a contact you already had, not with one the request gives.
2. The customer has exported what they want to keep: after the closing nobody of the tenant can sign in.
3. The request has an id (a ticket or a contract number). It is stored with the closing, so never use a person's name or address.

## 3. Close

```bash
python -m horizon.entrypoints.admin tenant-close --tenant <id> --slug <slug> --reference <request id>
```

The job runs with the database role `offboard_rt` and the realm's provisioning client. As with every role, create it in the environment before the migration that grants to it runs (`horizon.core.db_roles` lists the roles). It prints the date from which the data may be erased. The database sets that date, and nothing moves it earlier.

| What | When it stops |
|---|---|
| Users of the tenant | New sign-ins at once; an access token already given, within 5 minutes. A user of another tenant too signs in to that one again |
| API keys | Within 30 seconds |
| Bridge Agents and enrolment codes | At once |
| Schedules, mails, webhooks, other scheduled work | At once, except the daily audit seal and check |
| Workflows already running, and links already given to upload or download a file | They finish, or expire |

## 4. Reopen

```bash
python -m horizon.entrypoints.admin tenant-reopen --tenant <id> --slug <slug>
```

Users can sign in again, and keys, agents and schedules work as before. A schedule that missed starts makes one. Mails and webhooks kept meanwhile are sent. A later closing waits 14 days again.

## 5. When a command fails

| Message | Meaning | Do |
|---|---|---|
| `tenant_slug_mismatch` | The id and the slug are not the same tenant's | Nothing changed. Find out which one is wrong |
| `identity_provider_unavailable`, `identity provider: …` | If it came after the change in the database, keys and schedules are already in the new state and the users are not | Run the same command again: it completes, and keeps the date |
| `closing_changed` | Another command ran at the same time | Run again the one that should hold |
| `tenant_not_closed` | There is nothing to reopen | Check the id |

Closings and reopenings are in the tenant's audit log, as `tenant.closed` and `tenant.reopened`.
