# Comparing members with Keycloak

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-27 |
| **Related** | [Security §2](../01-architecture/08-multi-tenancy-and-security.md#2-identity) · [ADR-0023](../02-adr/0023-identity-worker.md) · [The workers](workers.md) · [The scheduler](scheduler.md) |

---

## 1. What it does

Every day the identity worker reads each tenant's members and their roles from Keycloak, and corrects our list of them (`tenancy.members`). The list is what the members screen shows, whom notices go to, and what planner seats are counted from. The comparison never changes Keycloak, so it cannot let anybody in or keep anybody out.

- **When:** each tenant at its own time between 22:00 and 02:00 UTC, with up to 2 hours of retries. Seats are counted at 03:00.
- **What is recorded:** one event in the tenant's audit log for each member corrected, `member.list_corrected`, with the roles and the state before and after. It never has the address. Who changed Keycloak is in the realm's admin events.
- **Then:** whoever the tenant's directory calls inactive and has access all the same is shut out ([provisioning](customer-provisioning.md)). That does change Keycloak, and its failure leaves the comparison as it is.
- **All or nothing:** a comparison that fails leaves the list as it was.
- **Tenants:** creating a tenant enrols it. For one whose creation stopped halfway: `python -m horizon.entrypoints.admin members-sync-enroll --tenant <id>`, with the `api_rt` role.

## 2. Comparing a tenant now

```bash
python -m horizon.entrypoints.admin members-sync --tenant <id>
```

It runs with the `identity_rt` role and the provisioner's secret, and prints how many members it compared and corrected. It keeps every check of the daily one, but a tenant with more than 2,000 corrections is corrected in parts, each of them whole. If it stops at a later part, the earlier ones stay: run it again, and see that the tenant still has an admin on its members screen, since only a run that ends warns of that.

## 3. Limits

| Limit | Value | Above it |
|---|---|---|
| Members lost at once (removed, disabled or left without a role) | More than 10 and more than 20 % of the list. Also any comparison that would leave the list empty | Refused. `--accept-losses`, once somebody has looked (§4.3) |
| Corrections at once | 2,000 | The daily one refuses. `members-sync` makes them in parts |
| Members of a tenant | 10,000 | Refused, also by the command: the limit is `MAX_MEMBERS` of `tenancy.domain.members_sync` |

## 4. Alerts

The rules are in `infra/observability/alerts/members.yaml`. No metric names a tenant: the identity worker's log has `tenant_id`.

### 4.1 MembersSyncAbsent

SEV2. No tenant was compared for 30 hours. Seats are counted from an old list.

1. `WorkerQueueUnserved` for `horizon-identity`, or a pod that restarts: follow [the workers' runbook](workers.md#5-alerts). Member changes and invitations wait too.
2. The worker runs: its log says `members not compared today`, and Temporal shows the last failure of each `members-sync` workflow. `identity_provider_unavailable`: Keycloak is down or cannot be reached. `identity_provider_refused`: the members client's secret or roles ([realm](../../infra/keycloak/README.md)).
3. No `members-sync` workflow was started: look at [the scheduler](scheduler.md).
4. A new environment has no comparison until its first night with a tenant.

### 4.2 MembersSyncFailing

SEV3. A tenant could not be compared within its 2 hours. The others were.

1. Find the tenant in the log line `members not compared today`, and the reason in its workflow, as above.
2. `tenant_not_found` or `organization_conflict`: no organization of Keycloak names the tenant, or two do. Correct the attribute `tenant_id` in the console.
3. Once the cause is gone, compare it now (§2), or let the next night do it.

### 4.3 MembersSyncRefused

SEV2. A comparison would have changed too much, so it changed nothing. The log line `members not compared` has the tenant and the numbers. It repeats every night until somebody acts.

1. **Members lost.** Look at the organization's members in Keycloak's console, and at the realm's admin events. Was the realm restored from an old copy, or the organization made again? Then correct Keycloak: the list is right.
2. **They really left,** and the customer confirms it: `members-sync --tenant <id> --accept-losses`.
3. **More than 2,000 corrections:** normal for a large tenant compared for the first time. Look at a few, then run `members-sync --tenant <id>`.
4. **More than 10,000 members:** raise the limit in the code after measuring a comparison of that size.

### 4.4 TenantWithoutAdmin

SEV2. The list had an active tenant admin and Keycloak has none now. Our API and commands never take the last one, except when a user is deactivated, so it was the console or the customer's identity provider. Nobody at the customer can invite or change members.

1. The log line `the tenant has no tenant admin now` has the tenant.
2. Ask the customer who the admin is, then `set-member-roles --tenant <id> --user <id> --role tenant-admin`.

It is told once, on the night it is found.
