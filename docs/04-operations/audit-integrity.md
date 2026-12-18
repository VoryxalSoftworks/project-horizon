# Audit integrity

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-18 |
| **Related** | [Security §10](../01-architecture/08-multi-tenancy-and-security.md#10-audit-log) · [Incident response](incident-response.md) |

---

## 1. What is checked

Each tenant's audit day is sealed into a digest, locked in the audit bucket. A check recomputes a period from `audit.events` and compares each day with its digest. A finding means the log, or the bucket, holds something it should not: treat it as a suspected tampering until shown otherwise.

```bash
python -m horizon.entrypoints.admin audit-seal --tenant <id> [--tenants-file F]
python -m horizon.entrypoints.admin audit-check --tenant <id> [--tenants-file F] --from 2026-12-01 [--to 2026-12-17]
```

Both run as the audit worker: the `audit_rt` database role and the audit bucket's identity. `audit-check` prints one line per finding, `<tenant> <day> <kind> [<event id>]`, and exits with 1 when it finds anything.

## 2. Findings

| Kind | Meaning | First steps |
|---|---|---|
| `changed` | The event is in the log and in the digest, with another hash: a column was updated | Compare the row with backups of the day. Find who held `horizon_owner` or an administrator account then. |
| `missing` | The digest has the event; the log does not: it was deleted | As above. Check whether a partition was dropped early. |
| `added` | The log has an event the digest does not: it was inserted into a sealed day | An event whose transaction committed more than an hour after its time lands here too: check its time against the seal's. Otherwise, as above. |
| `chain` | The digest does not follow the previous day's, or does not match its own events | The digest object itself is wrong: check the bucket's access logs. |
| `no-digest` | A day that should be sealed has none | The seal did not run, or failed: run `audit-seal`, which seals every missing day in order. If the day's log was changed meanwhile, the new digest covers the change: say so in the incident. |
| `rewritten` | The digest's key was written again after the seal | The locked first version is the one compared. Find who wrote the second version with the audit worker's credentials, and rotate them. |

Every finding other than a `no-digest` fixed by a late seal is a security incident ([SEV1 or SEV2](incident-response.md#1-severity-levels)). Never alter `audit.events` to clear a finding: record the cause in the incident.

## 3. What cannot be done

- A locked digest cannot be deleted, overwritten or have its retention shortened, by anyone, until it expires. That is the point: there is no procedure to "fix" a digest.
- A day is never sealed again. A digest written by mistake stays, and the incident explains it.
