# The provisioner

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-29 |
| **Related** | [ADR-0031](../02-adr/0031-platform-admins-and-the-admin-console.md) · [Security §4](../01-architecture/08-multi-tenancy-and-security.md#4-tenant-isolation) · [The admin console's API](../01-architecture/09-api-design.md#the-internal-admin-console) |

---

## 1. What it does

A platform admin asks for a tenant in the admin console. The console only records the request, in `tenancy.tenant_requests`. The provisioner (`python -m horizon.entrypoints.provisioner`, with the api's image) looks there every 5 seconds and creates the tenant: its organization in Keycloak, its row and its key, its scheduled work, and its two ClickHouse users.

It opens no port and nothing can call it. No chart deploys it yet: until its deployment ([roadmap](../../.github/roadmap/backlog/phase-1.toml), `p1-admin-console-provisioner-deploy`), a deployed environment creates tenants with the command `admin create-tenant`, which takes the same steps. A request made in its console waits, and says after 5 minutes that nothing works on it. Locally: `make provisioner`.

## 2. What it holds

| Variable | Value |
|---|---|
| `HORIZON_PG_HOST`, `HORIZON_PG_USER`, `HORIZON_PG_PASSWORD` | The role `provision_rt` |
| `HORIZON_OIDC_ISSUER`, `HORIZON_KEYCLOAK_PROVISIONER_SECRET` | The customers' realm and its client `horizon-provisioner` ([how the secret is made](../../infra/keycloak/README.md)) |
| `HORIZON_CH_URL`, `HORIZON_CH_KEY`, `HORIZON_CH_PROVISIONER_PASSWORD` | ClickHouse, the key that derives tenants' passwords, and the password of `<database>_provisioner` |
| `HORIZON_CH_DATABASE`, `HORIZON_CH_PASSWORD_VERSION`, `HORIZON_CH_CLUSTER` | As the api's, where they are not the defaults. With an old version it would make tenants that no runtime can read, so it rolls out with them in a [rotation](../01-architecture/08-multi-tenancy-and-security.md#43-database-roles-and-runtime-credentials) |
| `HORIZON_KEY_SERVICE`, `HORIZON_TENANT_KEY_PATTERN`, `HORIZON_TENANT_KEY_POLICY` | As the job of `create-tenant` |
| `HORIZON_OTLP_ENDPOINT` | The collector |

- It refuses to start with anything else (the ClickHouse administrator, the lake, the cache, Temporal, the grant key, another client's secret), and without one of its own. The last line it writes names the variable. Sandbox may lack the key service and ClickHouse.
- **`HORIZON_CH_PROVISIONER_PASSWORD` goes to the migration job too,** which makes that user, or gives it a new password, at each run (`horizon.entrypoints.clickhouse_migrate`). It is a random value of its own, not derived from `HORIZON_CH_KEY`: every runtime with that key could then sign in as this user. To change it, change it in both places and deploy.
- With that password, the migration job also makes ClickHouse's retention user when there is none. Only then does it make a MAC with `HORIZON_CH_KEY`, so in an environment without tenants its identity needs the right to.

## 3. How a request goes

| State | What it means |
|---|---|
| `waiting` | Nobody took it yet, or an attempt met an outage and the next one is at `next_attempt_at` |
| `creating` | An attempt is under way: 2 minutes at most |
| `done` | The tenant is complete |
| `failed` | It will not be tried again. Ask for the same slug and name again in the console: what is there is found, and there is never a second tenant |

An outage is tried again after 30 seconds, 1, 2, 5 and 10 minutes, then the request fails. A process that stops in the middle leaves the request `creating`; it is taken again 5 minutes after it was taken. At most 20 requests wait, and at most 50 are begun in 24 hours, without those that ended before anything was made. Ended requests are deleted after 90 days.

## 4. When it does not work

| What the console says (`reason`) | What to do |
|---|---|
| It has not moved for more than 5 minutes | The provisioner is not running, or does not reach the database. Read its log: a wrong setting stops it at the start |
| `identity_provider_refused` | The client's secret or its roles are wrong: [the realm's README](../../infra/keycloak/README.md). Correct it, then ask again |
| `identity_provider_unavailable`, `clickhouse_unavailable` | It is down, or the network policy does not let the provisioner reach it. Ask again once it is solved |
| `key_service_unavailable` | The key service did not answer, or refused: `error`, in the log line of the attempt, says which |
| `clickhouse_refused` | ClickHouse answered with an error, whose code is in `error` of the log line. For a wrong password or a missing role, run the migration job with the right `HORIZON_CH_PROVISIONER_PASSWORD` |
| `organization_conflict` | Keycloak has an organization with this slug that names no tenant, names another one, or is disabled. Find out whose it is before changing it |
| `slug_taken` | Another tenant has the slug, or had it: an erased tenant keeps it for 5 years. Use another. Also when the command `create-tenant` made the tenant meanwhile: it is there, and the request leaves it as it is |
| `daily_limit` | 50 requests were begun in the last 24 hours. The others go on by themselves. If the team did not ask for them, treat it as an [incident](incident-response.md): somebody has a platform admin's session or the console |
| `unexpected` | The log has the error, with the request's id |

The metrics are `horizon.provisioner.requests` (attempts, by the state they led to), `horizon.provisioner.lag` (seconds since the oldest due request fell due) and `horizon.provisioner.last_tick`. Alerts on them come with the deployment.

**Requests that nobody should carry out** (the console, or a platform admin's session, was in other hands). Stop the provisioner first. No role of the product can end them, so the database's administrator does, for the ids that were looked at:

```sql
UPDATE tenancy.tenant_requests
SET state = 'failed', reason = 'invalid_request', leased_until = NULL, ended_at = now()
WHERE ended_at IS NULL AND id IN ('<id>', '<id>');
```

Then start it again. Tenants that were made already are closed as any other ([offboarding](tenant-offboarding.md)); `tenant.created` in their log names who asked.

A request that nobody asks for again can leave an organization in Keycloak without a tenant. It has no member and opens nothing; the next request for that slug uses it.
