# Tenant offboarding

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-26 |
| **Related** | [ADR-0026](../02-adr/0026-close-a-tenant-before-erasing-it.md) · [ADR-0028](../02-adr/0028-erase-a-closed-tenant.md) · [Security §8](../01-architecture/08-multi-tenancy-and-security.md#8-lgpd-and-privacy) · [Data lifecycle](../01-architecture/02-data-platform.md#6-data-lifecycle-and-retention) |

---

## 1. Timeline

| Day | What happens | Can it be undone? |
|---|---|---|
| 0 (contract end) | `tenant-close`: access ends, nothing is deleted | Yes, with `tenant-reopen` |
| 14 or later | `tenant-erase` (§5) | No, once it starts |
| The day after | `tenant-erase` again, to look | — |
| About 23, by 30 | `tenant-certify` (§6) | — |

## 2. Before closing

1. There is a written request, and the person who sent it may end the contract. Check with a contact you already had, not with one the request gives.
2. The customer has exported what they want to keep: after the closing nobody of the tenant can sign in.
3. The request has an id (a ticket or a contract number). It is stored with the closing, so never use a person's name or address.
4. The last invoice is made, if the customer is invoiced. A closed tenant is not invoiced any more: `tenant-reopen` first if this was forgotten.

   ```bash
   python -m horizon.entrypoints.admin invoice-final --tenant <id> --last-month YYYY-MM
   ```

   It charges that month whole, makes any earlier month still missing, and prints the amount. The month can't be a future one, and no month after it is invoiced. It needs the API's identity, its grant key and Temporal.

   Close once it exits with 0. When it exits with 1, it says why:

   | It says | Do |
   |---|---|
   | `usage_not_counted` | No day of the month is counted yet. Wait for the daily count, at 03:00 UTC, and run it again |
   | `plan_price_missing`, `series_price_missing`, `seat_price_missing` | Record the price with `set-billing-terms`, then run it again. Give the first month and every other agreed price again: one left out is the price list's |
   | `plan_missing` | The plan of the month is not known. Invoice it by hand, then close |
   | Earlier months came first, no worker ended the job, or the job failed | Run it again |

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

## 5. Erase

**There is no way back.** Choose a quiet hour: ClickHouse rewrites files that hold other tenants' rows too.

1. Look first. It changes nothing:

   ```bash
   python -m horizon.entrypoints.admin tenant-erase-preview --tenant <id>
   ```

   It prints the tenant, its closing with the closing's id, what each store holds, and a line `refused:` for every reason not to erase. A second person reads it and compares it with the customer's request.
2. Solve what it refuses:

   | Refused | Do |
   |---|---|
   | The waiting period, a hold | Wait, or ask whoever made the hold |
   | The organization is enabled | A closing stopped half-way: run `tenant-close` again. Then check in the audit log what its users did since |
   | An identity provider is linked | Delete it in Keycloak's console: the job may not |
   | A user left the tenant before and still has an account | Answer with `user-delete` ([data subject requests](data-subject-requests.md)), or invite them where they belong |
   | A user of another tenant would be deleted with the membership | They came in through the identity provider: a realm administrator makes the membership a normal one |
   | A workflow is open | Let it finish, or end it in Temporal |
   | A store could not be checked | Fix it. In a realm older than #462, give `horizon-provisioner` the role `view-identity-providers` |

3. Silence `AuditSealMissing`, `AuditCheckMissing`, `AuditAddressesLate` and `AuditAddressesNeverCleared` for this tenant's id for 8 days: its daily audit ends here. The scheduler goes on clearing the addresses of its audit log by itself.
4. Erase, with the closing's id from the preview:

   ```bash
   python -m horizon.entrypoints.admin tenant-erase --tenant <id> --slug <slug> --reference <request id> --closing <closing id>
   ```

   The job needs the settings of every store: the database role `offboard_rt`, the ClickHouse administrator, the lake policy `offboard`, Keycloak's provisioning client and Temporal. Without one it does not start.
5. **The next day, run the same command again.** It looks for what was written meanwhile. Something found now costs a day; found at the certificate, it costs a week. Then seal the log: `audit-seal --tenant <id>`.

## 6. Certify

At least 7 days after something was last found, and once the lake's lifecycle has removed the old versions (about 9 days):

```bash
python -m horizon.entrypoints.admin tenant-certify --tenant <id> --slug <slug> --reference <request id> --output certificado.txt
```

It looks in every store again. If nothing is left, it locks the certificate in the audit bucket (`HORIZON_AUDIT_BUCKET`, policy `certificate`) and writes the customer's text in Portuguese. The same command writes the text again later.

It refuses on a database without the rule that clears the addresses and browsers of the audit log after 6 months (`audit.address_retention()`, API 0.24.0).

Then:

1. Send the text to the contact of the request.
2. The next day, `audit-seal --tenant <id>` and `audit-check --tenant <id> --from <7 months ago>`: the certificate's own event is sealed too. Run that `audit-check` again each month, from 7 months before its day, until 6 months after the certificate. No daily check looks at this tenant any more, and once an event is 6 months old, an address removed early cannot be told from one cleared on time.
3. A person schedules the deletion of the tenant's key, with the longest window ([security §6](../01-architecture/08-multi-tenancy-and-security.md#6-encryption-and-key-management)).

What stays, and why, is in [security §8](../01-architecture/08-multi-tenancy-and-security.md#8-lgpd-and-privacy). Nobody has to delete it: the scheduler clears the addresses of the log 6 months after each event, and deletes the rest 5 years later.

## 7. When a command fails

| Message | Meaning | Do |
|---|---|---|
| `tenant_slug_mismatch` | The id and the slug are not the same tenant's | Nothing changed. Find out which one is wrong |
| `identity_provider_unavailable`, `identity provider: …` | If it came after the change in the database, keys and schedules are already in the new state and the users are not | Run the same command again: it completes, and keeps the date |
| `closing_changed` | Another command ran at the same time | Run again the one that should hold |
| `tenant_not_closed` | There is nothing to reopen | Check the id |
| `erasure_refused` | Too early, on hold, the wrong closing, or something is in the way. The message says which | Solve it, and run the same command again |
| `tenant_erased` | A command would write for a tenant that is being erased, or was | Nothing: take the tenant off your list |
| Anything else, from `tenant-erase` | A store failed. The tenant stays closed, and part of its data may be gone | Run the same command again: it goes on from there |

The tenant's audit log has each step: `tenant.closed`, `tenant.reopened`, `tenant.erasure_begun`, `tenant.erased` (one each time something was found, with counts) and `tenant.erasure_certified`.

## 8. After a restore from a backup

**Before the restore**, list what the restored database will not know: the tenants erased since the moment it goes back to. Their certificates are in the audit bucket (`audit/tenant=<id>/certificate-*.json`), but a tenant that was erased and not certified yet has none. For those, take the ids from the database about to be replaced (`tenant.erasure_begun` in the audit log, tenant by tenant) or, when it is lost, from the requests and the logs of the operator jobs since that moment.

Then, before users come back, for each tenant of the list that the restored database has:

1. Run `tenant-close` if it is active. A database from before the closing makes a new waiting period of 14 days, and the tenant stays closed meanwhile.
2. Run `tenant-erase`, and `tenant-certify` a week later. A certificate that was issued before stays true for the day it was issued: keep the new one with it.
