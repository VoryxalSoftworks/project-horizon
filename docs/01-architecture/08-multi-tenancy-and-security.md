# 08 · Multi-tenancy & Security

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-22 |
| **Related** | [ADR-0010](../02-adr/0010-aws-sa-east-1-primary-region.md) · [ADR-0011](../02-adr/0011-keycloak-identity.md) · [SECURITY.md](../../SECURITY.md) |

Our customers give us their most sensitive commercial data: what they sell, to whom, at what price. Security is quality attribute #1 ([overview §1.1](00-overview.md#11-quality-attributes-in-priority-order)).

---

## 1. Tenancy model

| Model | Used for | Isolation |
|---|---|---|
| **Pooled** (default) | All tiers | Shared compute and databases; logical isolation by `tenant_id` in two independent layers |
| **Dedicated** ("silo", Phase 3) | Enterprise add-on | Separate AWS account per tenant from the same IaC modules; same code and release train |

A tenant = one customer company. A tenant can have several **workspaces** (business units) sharing users and master data, with separate plans and permissions.

## 2. Identity

```mermaid
flowchart LR
    U["User"] --> W["Web app"]
    W -- "OIDC Authorization Code + PKCE" --> KC["Keycloak<br/>(realm per environment,<br/>organization per tenant)"]
    KC -- "SAML / OIDC federation" --> IDP["Customer IdP<br/>(Entra ID, Google, Okta)"]
    KC -- "access token (JWT, 270 s)<br/>refresh token (rotating)" --> W
    W -- "Bearer JWT" --> API["api"]
    M["Machine client / integrations"] -- "API key → token exchange" --> API
```

- **Keycloak** ([ADR-0011](../02-adr/0011-keycloak-identity.md)) runs in our cluster, so identity data stays in-region and SSO is not priced per connection.
- Each tenant is a Keycloak **organization** with its own identity-provider links, email domains and policies (MFA required, session length).
- **SSO** (SAML 2.0 / OIDC) in all tiers; **SCIM 2.0** provisioning in Phase 2.
- **MFA** (TOTP / WebAuthn) mandatory for local accounts; delegated to the IdP for SSO users ([#194](https://github.com/VoryxalSoftworks/project-horizon/issues/194)):
  - **Local accounts.** After the password, every local account gives its WebAuthn key if it registered one, else OTP. One with neither sets up OTP on that sign-in and gets no token before. OTP comes first because every browser and authenticator app has it; a key is added from Keycloak's account console afterwards.
  - **Federated users.** A user of a tenant's identity provider signs in there and Keycloak asks nothing more: that provider's MFA applies. Their first sign-in makes a new account; it never links one to a local account with the same e-mail, whose second factor would then be skipped. Their access token carries the provider's alias in `idp`; a local sign-in has none. The second factor is enforced by Keycloak's flows, not by the API.
  - **Mail.** Keycloak sends password-reset and e-mail verification mail through the environment's SMTP (`HORIZON_SMTP_*`, Mailpit locally). A reset goes from the mailed link through the second factor the user already has before the new password; an account without one (not yet enrolled, or federated) is refused, so a mailbox alone takes over no account.
  - **A lost second factor.** No recovery codes: an operator confirms who is asking by a channel other than the account, then runs `horizon.entrypoints.admin reset-second-factor`, which deletes the user's OTP and WebAuthn credentials, ends their sessions and records `user.second_factor_reset` in each of their tenants. The user enrols again at the next sign-in. A federated user is refused: their provider resets it.
- Tokens: short-lived access tokens (270 s) with `tenant_id`, `user_id`, roles; rotating refresh tokens; revocation on user deactivation propagates within 5 minutes ([#195](https://github.com/VoryxalSoftworks/project-horizon/issues/195)): access tokens live 270 s, so with the API's 30 s of clock skew one is accepted at most 5 minutes, and the operator commands `deactivate-user` and `remove-member` disable the user or remove the membership, end every session of the user (which revokes the refresh tokens; sessions are per user, so a removal signs the user out of every tenant) and record `user.deactivated` or `member.removed` in each tenant concerned. A member brought in by the tenant's identity provider (a managed member) is not removed: Keycloak would delete the user, and so every tenant of theirs; they are disabled in that identity provider and with `deactivate-user`. The realm is code ([`infra/keycloak/horizon-realm.json`](../../infra/keycloak/horizon-realm.json)): the web app is a public client (Authorization Code + PKCE S256 only, no password grant); the tenant is the `tenant_id` attribute of the user's organization, in the `tenant_organizations` claim; `sub` is the user; roles are client roles of `horizon-api` (§3); the audience is `horizon-api`. A user in several organizations chooses one at sign-in ([#193](https://github.com/VoryxalSoftworks/project-horizon/issues/193)): the password comes first. The web app's first request has the scope `organization:*`, whose token names every organization of the user: the session's token for a user of one, while one that names several is refused by the API and dropped by the web app, which learns from it only that there is a choice. The web app then asks again with the scope `organization`, and inside the SSO session Keycloak shows its selection page without a new password; switching tenant is the same request ([#254](https://github.com/VoryxalSoftworks/project-horizon/issues/254)). `organization:<alias>` names a tenant directly, which is how the web app signs in to the last one used. A token from either names only that organization, a refresh keeps it, a forged choice of an organization the user is not in yields no tenant, and the API still refuses zero or several. The list of a user's organizations is never shown before the password. The web app keeps its tokens in memory only ([frontend §2.1](10-frontend.md#21-sign-in-and-route-guards)). Creating a tenant creates its organization ([#192](https://github.com/VoryxalSoftworks/project-horizon/issues/192)):
  - **Order.** The operator command (`horizon.entrypoints.admin create-tenant`) first makes the organization, with alias and name the tenant's slug and attribute `tenant_id` a new tenant id, then the tenant row with that id, and inside the row's transaction the tenant's key (§6). No tenant row exists without its organization and its key.
  - **Retries.** A retry with the same slug and name completes a creation that failed in between, or returns the tenant. An organization whose `tenant_id` is missing, not exactly one UUID, or names a tenant of another slug is refused and left as it is.
  - **The client.** The command authenticates as the realm's confidential client `horizon-provisioner`. Its service account holds only `manage-organizations`, `view-organizations` and `manage-users` of `realm-management`; `manage-users` is for revoking access and for changing members' roles (§3). It reaches every user of the realm: it can also create users, reset their credentials and map `horizon-api` roles, but not grant the realm's admin roles or impersonate. The tenancy module's adapter is the only code that calls Keycloak's admin API (ADR-0011).
  - **The secret.** Managing organizations includes setting any organization's `tenant_id`, which is what the API binds a request to, and managing users includes disabling any user. The secret (`HORIZON_KEYCLOAK_PROVISIONER_SECRET`, set per environment by a human) is therefore held only by the operator job: api and worker processes outside the local environments refuse to start with it (`horizon.core.settings.refuse_job_credentials`), and the realm's admin events record its changes.
- **API keys** for machine access: scoped (read / write, modules), stored hashed (Argon2id), shown once, expiring by default after 12 months. Bridge Agents use **mTLS client certificates** instead ([integrations §3](03-integrations.md#3-bridge-agent)).
- **Support access** by Horizon staff: time-boxed (max 4 h), approved by a tenant admin through an in-app request, read-only by default, fully audited, and visible to the tenant.

## 3. Authorization

Two dimensions: **what** you can do (roles → permissions) and **where** you can do it (data scopes).

| Role (default) | Can | Permissions |
|---|---|---|
| Tenant admin (`tenant-admin`) | Manage users, SSO, connectors, billing, feature flags; read the audit log and usage; configure data quality; start and schedule forecast runs; load data; no plan editing unless also a planner | `users.manage` · `sso.manage` · `connectors.manage` · `billing.manage` · `audit.read` · `usage.read` · `feature_flags.manage` · `forecast_runs.start` · `forecast_schedules.manage` · `data_quality.configure` · `data.ingest` · `data.read` |
| Planning admin (`planning-admin`) | Configure hierarchies, forecast configs, S&OP templates, policies; start and schedule forecast runs; manage events; load data | `hierarchies.configure` · `forecast_configs.configure` · `sop_templates.configure` · `planning_policies.configure` · `forecast_runs.start` · `forecast_schedules.manage` · `events.manage` · `data.ingest` · `data.read` |
| Demand planner (`demand-planner`) | Edit `statistical` overrides, `consensus`; manage events | `overrides.edit` · `consensus.edit` · `events.manage` · `data.read` |
| Supply planner (`supply-planner`) | Inventory policies, recommendations | `inventory_policies.manage` · `recommendations.manage` · `data.read` |
| Contributor (`contributor`) | Edit specific input measures (for example `sales_input`) within a data scope; comment | `input_measures.edit` · `comments.write` · `data.read` |
| Approver (`approver`) | Approve stages and publish plans | `stages.approve` · `plans.publish` · `data.read` |
| Viewer (`viewer`) | Read | `data.read` |

- **Data scopes** restrict any permission to a set of hierarchy nodes, for example "Contributor on `sales_input` for location region = South, channel = Key Accounts".
- Roles are the client roles of `horizon-api` in the access token. A caller holds every permission of each of their roles (`permissions_for`, `horizon.core.permissions`); a role the table does not name grants nothing. `GET /v1/me` answers the caller's roles and permissions, for the web app to guard its routes and hide actions; the API enforces each permission on its own. A test keeps the table and the code equal.
- Every `/v1` route declares the one permission it needs (`require_permission`, `horizon.core.http.permissions`); any other caller, or a token with no role of the API, gets `403 forbidden`. The one exception is `GET /v1/me`, which describes only the caller: any valid access token may call it, and it declares why it needs no permission (`no_permission_needed("reason")`). A test fails for a route that declares neither, or both, and another names the exception, so no route is opened unnoticed. A workflow is started by a route, or by a schedule that a route set, so its permission is that route's; activities run as the system and check none.
- An operator sets a member's roles with `set-member-roles` (`horizon.entrypoints.admin`), which ends the member's sessions and records `member.roles_changed` with the roles before and after (§10), also when they were the same: roles live in Keycloak, so a change can fail halfway, and the same command completes and records it. It runs as `horizon-provisioner` (§2), a credential no api process may hold, so tenant admins change roles once user management has its API ([#77](https://github.com/VoryxalSoftworks/project-horizon/issues/77)). Client roles belong to the Keycloak user, not to an organization, so a user of several organizations is refused (`roles_shared`). A role taken away stops working within 5 minutes, when the member's last access token expires.
- Permissions are evaluated in the `identity` module's policy engine (a pure function: user, action, resource, scope → allow / deny + reason), used by the API, workers, copilot tools and the grid query compiler (which injects scope filters into every query).
- Stage-based permissions: the S&OP stage can narrow edit rights (for example `sales_input` is editable only during demand review).

## 4. Tenant isolation

Tenant isolation is the biggest launch risk. The design answers two different failures:

- **A missing filter** (a query that forgets `tenant_id`). The database layers below catch this on their own.
- **A wrong tenant context** (the code believes it is acting for tenant B while serving tenant A). Both the application filter and the database policy would follow that wrong value, so a second filter layer does not help. The defence is to **mint the tenant context in very few places**, from verified credentials only, and to make every downstream credential tenant-bound, so a mistake fails closed instead of reading another tenant's data. See [ADR-0016](../02-adr/0016-tenant-context-and-least-privilege-credentials.md).

### 4.1 Where the tenant context comes from

`TenantContext` can be created in exactly four places, each a small module owned by security code owners:

| Entry point | Source of the tenant | Verification |
|---|---|---|
| `api` and `copilot` request middleware (`horizon.core.http.access_tokens`; in the local environment only, `horizon.core.http.dev_identity`) | The `tenant_id` of the single organization in a verified access token (RS256 signature against the issuer's cached JWKS, issuer, audience, expiry, `typ` Bearer) | No header, path, query parameter or body field can set or override the tenant. Resource IDs in requests are looked up *within* the context; a resource of another tenant is simply not found (404). To work without Keycloak, the local web app may use a development identity (`HORIZON_DEV_TENANT`, `HORIZON_DEV_ROLES`): the caller of any request without a token. The settings refuse it unless `HORIZON_ENVIRONMENT=local`, and the API checks again before it starts. A request with a token is always verified as one. |
| Ingestion gateway (`horizon_gateway.identity`) | The tenant in the agent's mTLS client certificate (its `urn:horizon:agent:<tenant_id>:<agent_id>` URI SAN), signed by the agent CA at enrolment. At enrolment itself, the tenant a one-time code names ([ADR-0022](../02-adr/0022-agent-enrolment-and-agent-ca.md)): the code's SHA-256 must match a pending agent of that tenant, read under RLS in that context, before anything is signed | The edge verifies the chain and forwards the certificate; the gateway verifies the chain again (signatures, dates, client-auth usage), then, inside the tenant's context, that the agent's record is active and names the certificate's SHA-256. The record is the revocation list: a revoked agent or a certificate rotation replaced is refused (`401 agent_refused`) ([integrations §3.3](03-integrations.md#33-ingestion-gateway)). **Trust boundary:** a certificate is not secret, so only the edge may reach the gateway (NetworkPolicy), and the edge replaces the header a client sends. |
| Temporal workers and ML jobs | A **tenant grant** in the workflow input: `{tenant_id, workflow_id, issued_at, expires_at}`, authenticated with HMAC-SHA-256 under a KMS key by the code that starts the workflow (itself inside an authenticated context; `horizon.core.grants`) | The worker's interceptor checks, before every activity, the MAC (through the key service), that the grant's `workflow_id` is the running workflow and names the grant's tenant and the workflow's type, and that the grant has not expired (at most 7 days). Only then does it create the context. An activity cannot run without a valid grant, and a rejected grant fails it without retries. Each worker remembers grants it has verified for an hour, so a workflow costs about one key service call per worker. **One run chain per grant:** the code that starts the workflow records, in `platform.grant_runs`, the started run's `first_execution_run_id` for the grant before `start_tenant_workflow` returns. The worker's workflow interceptor puts the running chain in every activity's header, and the interceptor refuses a chain that is not the recorded one. Continue-as-new, retries and a reset keep the chain; a new start of the same id gets a new one (`ALLOW_DUPLICATE`, `TERMINATE_EXISTING`, or after retention), so a grant copied from a workflow's history fails closed there (`TenantGrantRejected`). The record never fails a start: if it cannot be written within about 2 seconds (the database is down), or an activity runs before it commits, the first activity that runs with the grant records its own chain. Only then could a copy that runs an activity first own the grant; the honest run would fail closed. The payload codec keeps grants out of readable history. Each worker remembers the chains it has checked, so a run costs one database query per worker, not one per activity (`horizon.core.workflows.runs`). A daily purge per tenant deletes the records of expired grants (`horizon.core.workflows.grant_runs_purge`). |
| Scheduler (`horizon.core.schedules`, [ADR-0020](../02-adr/0020-scheduled-tenant-starts.md)) | The tenant of a due row of `core.due_work`. The API writes a schedule's row in the transaction of a schedule it saved from a verified context. A `SECURITY DEFINER` trigger on `core.outbox` writes the `outbox-dispatch` row of an inserted event's tenant, and one on `platform.grant_runs` the `grant-runs-purge` row of a recorded grant's tenant, so no runtime that only writes those rows holds a grant on `core.due_work`. The API's role cannot change a row's tenant or item (column privileges), and a row references its tenant, so it goes when the tenant goes | The starter reads the schedule in that tenant's context, under RLS, before it starts anything: a row that names another tenant's item finds nothing and starts nothing. The purge of expired grant records reads nothing first: it names no item of a tenant's, only the row's own tenant, whose expired records it deletes under RLS. The start then gets a grant for its own workflow id, like a start from the API, under the API's identity |
| Tenant provisioning (`horizon.core.provisioning`) | The id of the tenant being created, generated by `tenancy.application` | No `TenantContext` is made: a new tenant has no credential yet. The id is bound to the one transaction that inserts the tenant's row, and an import-linter contract lets only `tenancy.application` import the module (static imports in `backend/src`; review covers the rest) |
| Operator commands (`horizon.core.operator`, [ADR-0021](../02-adr/0021-operator-tenant-context.md)) | The tenant id an operator gives to a command of `horizon.entrypoints.admin` (`remove-member`, `set-member-roles`, `set-plan`, the enrolments of `create-tenant`, `outbox-parked`, `outbox-redrive`, the audit of `deactivate-user`, `audit-seal`, `audit-check`) | The operator's own access: a one-off operator job with the platform's database and Keycloak admin credentials, never an api or worker pod. Every change is audited with an operator actor. An import-linter contract lets only `horizon.entrypoints.admin` import the module |

Every other piece of code receives a `TenantContext` object. It never builds one from a raw ID. PostgreSQL work for a tenant runs in `UnitOfWork.transaction(context)` (`horizon.core.unit_of_work`), which refuses to start without a context and sets `app.tenant_id` with `SET LOCAL` for that transaction only.

### 4.2 Isolation layers per store

| Store | Application layer | Infrastructure layer |
|---|---|---|
| PostgreSQL | Repository base class requires a `TenantContext`; every query is built with it | **Row-level security** on all tenant tables, `ENABLE` and `FORCE`, with one policy for reads and writes: `USING` and `WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)`. `SET LOCAL app.tenant_id` per transaction from the context; without it, or with the empty value it leaves once the transaction ends, no row matches (`horizon.core.tenant_tables`). Runtime roles are not table owners and are `NOBYPASSRLS` (§4.3). |
| ClickHouse | Query compiler injects `tenant_id = {param}` in every query; no raw SQL accepted from callers | **Tenant-scoped read identity**: the query layer connects as the tenant's own ClickHouse user `t_{tenant}`. That user's `SQL_tenant_id` setting is fixed by a `CONST` constraint, and a row policy on every tenant table (`USING tenant_id = toUUID(getSetting('SQL_tenant_id'))`) applies to all tenant users. A query that forgets its filter returns only that tenant's rows, and the setting cannot be changed from the session. |
| S3 | Paths built only from `TenantContext` | Each runtime has its own IAM role (§4.3). Jobs get session policies limited to `tenant={id}/*` (ML jobs: to the run's inputs and outputs only); per-tenant **KMS keys**, so decryption fails outside the tenant's key grant |
| Redis | Key prefix `t:{tenant_id}:` built from the context by the cache helper (`horizon.core.cache`, which takes a `TenantContext` and hashes the caller's key parts); cached values also carry the tenant ID and are checked on read | Cache only; short TTLs (60 s default, 1 h at most); no data that is not rebuildable. Invalidation replaces a per-tenant, per-resource generation after the write commits, so a read that raced the write cannot store the old value; a cache that fails, or takes over 50 ms of its own time to answer a pipeline (at most 100 commands), is bypassed, and skipped for 1 s after three such pipelines in a row |
| Temporal | Workflow IDs and search attributes include `tenant_id`; activities verify the signed tenant grant | Payload **encryption codec** (`horizon.core.workflows.codec`) on every client and worker: AES-256-GCM under a data key wrapped by the tenant's key (`HORIZON_TENANT_KEY_PATTERN`), so Temporal Cloud stores only ciphertext. The codec takes the tenant from the payload's workflow id: a payload of another tenant is refused before any key is asked, its data key unwraps only under its own tenant's key, and a plain payload is refused; with no tenant in the context nothing is encoded or decoded. Failure messages and stack traces travel encrypted inside the failure (the error type, a fixed name, stays readable). Within one tenant a payload is not bound to its workflow; what an activity acts on is, by the grant. Each process keeps a tenant's data keys for an hour, so a workflow costs about one key service call per process per tenant-hour. Headers and search attributes are not encrypted and carry no business values. **Reading history:** operators see ciphertext; there is no codec server, because one would decrypt any tenant's payloads for whoever reaches it. Debugging goes through logs and traces. |
| Exports | Downloads go through `GET /v1/exports/{id}/download`, which checks the session's tenant and the user's permission, then redirects to a pre-signed URL valid for 60 seconds | Object keys under the tenant prefix, encrypted with the tenant key |
| Logs / traces | `tenant_id` attribute on every span and log; no row-level business data logged | Log pipeline redaction rules for known sensitive fields |

### 4.3 Database roles and runtime credentials

Each runtime role gets its own credentials with the least privilege it needs. No runtime uses an owner or administrator account.

| Identity | PostgreSQL | ClickHouse | S3 / KMS |
|---|---|---|---|
| Migration job (pre-deploy only) | `horizon_owner`: owns the schemas; the only role that can run DDL. Never mounted in a runtime pod. | `ddl_admin` (`HORIZON_CH_ADMIN_*`): migrations, and each tenant's users when the tenant is created | — |
| `api` | `api_rt`: DML on the tables of modules it serves; `NOBYPASSRLS`; not an owner. On `core.due_work`, the one tenant table without RLS, column privileges only, and no update of the tenant, kind or item. On `platform.grant_runs`, `INSERT` only | Tenant read users `t_{tenant}` | Write `uploads/`, read `exports/`, under any tenant prefix; no list, no delete |
| `worker` | `worker_rt`: DML on ingestion, planning, inventory tables; only `SELECT` and `DELETE` on `platform.idempotency_keys`, for the daily purge of expired keys; `DELETE` on `platform.grant_runs` only where the grant has expired | Tenant batch users `t_{tenant}_batch`: `INSERT` only on the projection tables, and only rows of their tenant; `<database>_retention`: `ALTER DELETE` on `forecast`, `demand_history` and `snapshot_files`, no `SELECT` or `INSERT`; row policies do not limit deletes, so only the worker's retention code holds it and every delete names its tenant (02 §4.4) | Read `models/` (pretrained weights, no tenant data); read / write the tenant prefixes (`uploads` … `exports`), list them; nothing outside `tenant=*/`; no bucket settings |
| Audit worker | `audit_rt`: `SELECT` on `audit.events`, one tenant at a time, and `SELECT` and `INSERT` on `platform.grant_runs` | None | Its own audit bucket: write each digest once with its retention, read it back, list `audit/tenant=*`; no delete, nothing in the lake |
| `copilot` | `copilot_rt`: read-only on the semantic-layer views, write on `copilot.*` | Tenant read users `t_{tenant}`, with a stricter settings profile | None |
| Ingestion gateway | `ingest_rt`: agents, uploads, batches, the mappings it reads, audit inserts, the ids of the snapshots a batch made, and `INSERT` only on `platform.grant_runs` | None | Write `uploads/` (the pre-signed uploads it issues) under any tenant prefix; no read, list or delete |
| ML jobs (Ray) | **No database access**; inputs and outputs go through S3 and Temporal activities | None | One run's inputs (read) and outputs (write) |
| Benchmark harness | None | None | Read `benchmarks/public/` (public datasets only), no write, no tenant prefix |

- PostgreSQL logins on AWS use IAM database authentication bound to each pod's Kubernetes service account (IRSA), so credentials are short-lived and never stored in configuration; Aurora and its roles arrive with [#94](https://github.com/VoryxalSoftworks/project-horizon/issues/94). Locally and on sandbox, which has no IAM, each role has a password: from the local defaults, or from External Secrets on sandbox, where CloudNativePG declares the roles as managed roles ([#91](https://github.com/VoryxalSoftworks/project-horizon/issues/91)).
- The retention of snapshots runs through one `SECURITY DEFINER` function per dataset, `ingestion.remove_demand_snapshots` (02 §2.4) and `ingestion.remove_inventory_snapshots` (02 §2.5), each with a fixed `search_path`. Only `worker_rt` may execute them, and the runtime roles hold no `UPDATE` or `DELETE` on snapshot tables. The rule (keep the newest 26 and every referenced version) is in the function, so a worker can delete nothing else. Each refuses to run without a bound tenant, names that tenant in every statement, and refuses to run if its owner is a superuser or `BYPASSRLS`, which forced RLS would not bind.
- Outbox delivery (02 §5): `worker_rt` may update only the delivery columns of an outbox event (not its topic, payload or times), may delete only delivered events (a restrictive policy), and records consumed events (`core.consumed_events`, forced RLS). `api_rt` may read only the ids and times of outbox events, for the scheduler's look at a tenant's oldest one and the operator's count of parked ones. It may also make the bound tenant's parked events pending again, only through the `SECURITY DEFINER` function `core.redrive_outbox`, which refuses to run without a tenant, returns topics and counts, and cannot change a topic or payload or mark an event delivered. `admin outbox-redrive` uses it; api pods share the role, so they could call it too, with the same limits. The dispatcher's workflow id is fixed per tenant, so it may run again after the previous run closes (`reuse_id`). Each start still gets a grant of its own, for that id, that lasts the run's 30-minute budget.
- Roles belong to the cluster, so migrations never create them; they only grant privileges, recorded in `backend/migrations/privileges.toml`. `horizon.core.db_roles` declares the roles, and locally and in CI `python -m horizon.entrypoints.db_roles` creates them (`make up` runs it).
- Tenant grants use an HMAC key held by the key service (`HORIZON_GRANT_KEY`). The API and the ingestion gateway may only make MACs and the worker may only check them (`kms:GenerateMac` and `kms:VerifyMac` on AWS), so a compromised worker cannot mint a grant; the KMS key policy names the two roles itself, so no broader IAM policy in the account can use the key. Locally, the `local` key service derives its MAC key from the local key. The OCI Vault adapter ([#166](https://github.com/VoryxalSoftworks/project-horizon/issues/166)) brings grants to sandbox; until then a sandbox worker refuses to start.
- Lake access comes from one definition, `infra/lake/policies/{api,worker,gateway,benchmark}.json` (the gateway's identity is created locally; its cloud identities come with its deployment). On AWS each runtime's workload role attaches its IAM policy (with the lake key, through S3 only). On OCI, whose S3 API takes no workload principal, each runtime has an IAM user with a Customer Secret Key that reaches the pod through External Secrets; OCI cannot limit listing to a prefix, so there the worker may list the lake bucket's names. Locally, `make up` creates one MinIO user per runtime, and each process uses its own. The benchmark harness has an identity of its own that reads only `benchmarks/public/`: on OCI it gets no listing at all, since a bucket-wide listing would show tenant ids, and on AWS it may only decrypt with the lake key. Job sessions scoped to one tenant prefix replace the worker's tenant-wide access for ML jobs when they arrive.
- ClickHouse tenant users (`t_{tenant}` reads, `t_{tenant}_batch` loads) are created when a tenant is created (`horizon.entrypoints.admin`), with the ClickHouse administrator, and `admin clickhouse-identities` creates or updates them for existing tenants. Each user's `SQL_tenant_id` is a `CONST` setting. Row policies limit reads to the user's tenant, and a check constraint on every tenant table refuses an inserted row of another tenant, so a batch user cannot write into another tenant either. Passwords are derived, not stored: `base64url(HMAC(HORIZON_CH_KEY, user, version))`, made by the key service (KMS on AWS, the local key locally). ClickHouse keeps their SHA-256 only. A runtime derives a tenant's password when it first needs it and keeps it in memory. There is no per-tenant secret to store or fetch, and no secrets store on either substrate. A rotation takes two passes of `clickhouse-identities` with a new `HORIZON_CH_PASSWORD_VERSION`. The first makes each user accept the new password and the previous one, while the runtimes roll out. Once every runtime has the new version, `--retire-previous` drops the old password. The ClickHouse administrator is held only by jobs (migrations, `admin` commands), never by a runtime: the API and worker refuse to start with `HORIZON_CH_ADMIN_*` outside the local environments. `HORIZON_CH_URL` must be `https://` there. A runtime that can make these MACs can sign in as any tenant's ClickHouse user. That is the same reach as a connection pool fetching every tenant's stored password, and the key never leaves the key service. One HTTP connection pool serves every tenant: credentials go with each request.
- **What still depends on the context being right:** the choice of ClickHouse user, KMS key and RLS setting all come from the context. Getting the context wrong is therefore the failure that matters most, which is why §4.1 keeps the places that create it few, small and tested.

### 4.4 Continuous verification

- **Cross-tenant test suite**, run on every pull request. It creates two tenants with overlapping codes and tries each path with the other tenant's identifiers; any result other than "not found" or "forbidden" fails the build:
  - every API endpoint and WebSocket subscription;
  - every copilot tool;
  - **background jobs**: start each workflow type for tenant A with resource IDs of tenant B, and replay a workflow with a grant signed for another workflow;
  - **cached results**: warm the cache as tenant A, then request the same view as tenant B;
  - **export downloads**: request A's export as a B user, reuse an expired redirect URL, and reuse A's download endpoint with a B token;
  - webhook deliveries and notifications, which must only ever reach the owning tenant's endpoints and users.

  It lives in `backend/tests/migrations/test_cross_tenant_storage.py` (every tenant table as every role, every ClickHouse table) and `test_cross_tenant_access.py` (routes, activities, cache, lake). It reads tables, routes, activities and cache resources from the catalogs and the code: a new one is attacked as it is, or fails the build with what to add. A new lake reader outside a forecast run's tables needs its own case. Expired links are tested in `backend/tests/integration/test_lake_local_stack.py`. WebSocket subscriptions, copilot tools and webhooks join the suite with their code.
- **Credential tests:** a tenant ClickHouse user that tries to change `SQL_tenant_id` gets an error; runtime PostgreSQL roles cannot `ALTER`, `DISABLE ROW LEVEL SECURITY` or `SET ROLE` to an owner.
- **Nightly checks in staging:** RLS is enabled and forced on every table with a `tenant_id` column; runtime roles hold no privileges beyond the declared matrix (§4.3); every ClickHouse tenant table has the row policy.

## 5. Network security

- Public entry for users only through **CloudFront + AWS WAF** (managed rule sets, rate limiting, geo rules if a tenant asks) → ALB.
- Bridge Agents use a **separate entry point**: their own hostname and load balancer with mTLS verification, routed only to the ingestion gateway in its own namespace ([integrations §3.3](03-integrations.md#33-ingestion-gateway)).
- Everything else in **private subnets**; databases not reachable from the internet; VPC endpoints for S3, KMS, Secrets Manager, ECR.
- **Egress control** from the cluster through NAT with an allow-list proxy for the external services we call (LLM provider, weather API, billing provider, customer cloud ERPs). ML node pools have no internet egress at all.
- Kubernetes **NetworkPolicies**: default deny; explicit allow per role.
- Temporal Cloud reached through AWS PrivateLink.

## 6. Encryption and key management

| Data | At rest | In transit |
|---|---|---|
| PostgreSQL | AES-256 (KMS, platform key); sensitive columns (connector configs, personal data) additionally encrypted at application level with the tenant key | TLS 1.2+ |
| ClickHouse | EBS encryption (KMS) | TLS between clients and nodes and between replicas |
| S3 lake | SSE-KMS with **per-tenant customer managed keys** | TLS |
| Temporal payloads | Application-level codec (tenant key) | TLS / PrivateLink |
| Secrets | AWS Secrets Manager | TLS |

- **Envelope encryption**: tenant KMS keys wrap data keys. Each tenant's key is named by `HORIZON_TENANT_KEY_PATTERN` (`{tenant_id}` replaced; `alias/horizon-<env>-tenant-{tenant_id}` on AWS). Today the tenant key protects workflow payloads. The lake is still encrypted under the environment's key ([#396](https://github.com/VoryxalSoftworks/project-horizon/issues/396)), and no encrypted column exists yet.
- **Creating a tenant key** ([#290](https://github.com/VoryxalSoftworks/project-horizon/issues/290)): `admin create-tenant` makes it in the transaction that inserts the tenant, before the commit, so a tenant that can be read has its key. If the key cannot be made, no tenant is left, and the same command again completes both. On AWS the command creates a symmetric key with the tenant's policy, tags it with the environment and the tenant, turns on rotation, and creates the alias last: an alias always names a finished key. An alias that names anything else (a disabled key, another tenant's) is refused. A call that stops before the alias leaves an unused key, which holds no data. A failed call logs its id; one left by a process that ended is found by its tags and its missing alias. An operator checks that no alias names the key, then schedules its deletion.
- **Who may do what** (`infra/terraform/modules/aws-environment/tenant_keys.tf`). The API and worker roles have `kms:GenerateDataKey` and `kms:Decrypt` on this environment's tenant keys, only with the encryption context `horizon:key_ref`; each key's own policy accepts only its own tenant's reference. The operator job creates keys, and its policy lets it neither use them, nor change a key's policy, nor reach a key of another environment. It is a job and never a runtime: the API and worker refuse to start with `HORIZON_TENANT_KEY_POLICY`. The account administers the keys and cannot use them; whoever may change key policies in the account could grant themselves use, which CloudTrail records (`PutKeyPolicy`). The ingestion gateway and the audit worker have no tenant key access on AWS yet ([#395](https://github.com/VoryxalSoftworks/project-horizon/issues/395)).
- **Rotation**: KMS rotates each key's material every 365 days. The alias and the key id stay, and data keys wrapped before still unwrap, so nothing is encrypted again.
- **Customer-managed keys (BYOK)** for dedicated deployments in Phase 3.
- Tenant offboarding includes **crypto-shredding**: once the tenant's data is deleted, a person schedules its KMS key for deletion with the longest window, 30 days. The key stops working at once, although processes keep a data key they already hold for up to 1 hour, and until the window ends the deletion can be cancelled. After it, any leftover copy encrypted under the key is unreadable for good. No runtime has permission to delete a tenant key, and neither does the operator job.

## 7. Application security

- OWASP ASVS level 2 as the baseline for the web app and API.
- Pydantic validation on every input; output schemas; no dynamic SQL from user input (query compilers only).
- CSRF is not applicable to bearer-token APIs; strict CORS; a Content-Security-Policy that runs scripts from the site's own origin only, never inline ([frontend §2.1](10-frontend.md#21-sign-in-and-route-guards)); `SameSite` cookies only for the Keycloak session.
- File uploads: size limits, type sniffing, parsed in an isolated worker pod with no network egress; XLSX formulas never evaluated; CSV injection protection on exports (prefix cells that begin with `=`, `+`, `-`, `@`; XLSX cells are written as strings or numbers, never formulas; Parquet columns are typed, so a value is never read as a formula).
- Dependency scanning (Dependabot / Renovate, `pip-audit`, `npm audit`), SAST (Semgrep / CodeQL), container scanning (Trivy), IaC scanning (Checkov) in CI. Images signed (cosign) and verified at admission.
- **Annual external penetration test** before every major release; first one before the first paying customer.
- Bug bounty (private) from Phase 2.

## 8. LGPD and privacy

Horizon processes mostly **business data**. Personal data is limited to: users of the platform (name, email, activity) and, in some tenants, customer master data that identifies individuals (for example sole proprietors, CPF-based customers).

| LGPD topic | Approach |
|---|---|
| Roles | Horizon is the **operator** (processor) for customer data and the **controller** for its own user account data |
| Legal basis | Contract execution (users); the customer is responsible for the basis of the data they send |
| Data minimisation | Connectors' default mappings **do not import** personal identifiers (CPF, personal names, addresses) unless needed; customer codes are used as opaque keys. A PII detector flags CPF / email / phone patterns in ingested columns and warns the tenant admin. |
| Data subject rights | Admin tools to export, correct and delete a user's data; customer-side requests handled through the tenant |
| International transfer | Data stays in sa-east-1. Sub-processors outside Brazil (for example the LLM provider) receive only the minimum needed, under standard contractual clauses, and are listed publicly |
| Sub-processor list | Published and versioned; customers notified 30 days before changes |
| DPO (Encarregado) | Appointed and published, as LGPD requires |
| Records of processing | Maintained by the security & compliance owner |
| Incident notification | To affected customers without undue delay, and supporting them in notifying the ANPD within the regulatory deadline |

## 9. Usage metering and limits

- The `billing` module records meters ([pricing §5](../00-product/pricing-and-packaging.md#5-what-the-platform-must-meter)) in PostgreSQL from events (copilot questions) and daily jobs (active series, storage).
  - **Implemented** (#113): active series.
  - Planner seats and storage come with a later issue (#319). Seats need identity tables in PostgreSQL, and storage needs per-tenant sizes.
- **Daily records** go in `billing.usage_daily`, one per tenant, meter and UTC day.
  - They are append-only. The worker may only insert and read them, and the API may only read them.
  - A trigger refuses UPDATE, DELETE and TRUNCATE from any role, the owner included.
  - The first write of a day wins, so a repeated job changes nothing.
- **The daily job** is a `daily-usage` row of `core.due_work` per tenant ([ADR-0020](../02-adr/0020-scheduled-tenant-starts.md)).
  - At 03:00 UTC it counts the day that ended, on the `horizon-billing` queue.
  - The count is one ClickHouse query as the tenant's reader (forecasting's `active_series`).
  - `admin create-tenant` enrols each new tenant, and `admin billing-enroll` enrols tenants made before.
  - A day the scheduler missed is not counted later: usage is what holds on the day it is counted.
- **Plans** are in `billing.subscriptions` (`admin set-plan`), with a negotiated active series limit for Enterprise.
  - The limits are pricing §3's hypothesis.
  - `billing.check_limit` is the one rule for every meter: a warning at 80 % and at 100 %, and a block only for a hard meter past 100 %.
- **Warnings** go in `billing.usage_warnings`, also append-only, once per meter, month and threshold.
  - Each warning is audited as `usage.limit_warning`.
  - `GET /v1/usage?month=` returns them to tenant admins, with the daily records, the month's peak, the limit and its state.
  - Delivery by email or in the app comes with notifications.
- **Entitlements** (features, limits) are resolved by `tenancy.entitlements(tenant)` and cached for 60 s. Features are gated in the API (authoritative) and in the UI (presentation only).
- **Fair-use protection**: per-tenant concurrency limits on forecast runs and exports, per-user API rate limits (token bucket in Redis), a cap on concurrent Ray clusters and vCPUs per tenant, and ClickHouse workload limits per tenant ([data platform §4.5](02-data-platform.md#45-workload-isolation)).

## 10. Audit log

- Every action that changes state is written to `audit.events`: who, what, when, where (IP, user agent), references to what changed, request ID and trace ID. A workflow's event has no request or trace ID until workers carry traces ([#171](https://github.com/VoryxalSoftworks/project-horizon/issues/171)); its actor, the workflow's id, names the upload that a user's event also names. Reads, refused requests and sign-ins are not.
- An event holds references: ids, versions, counts and codes. It never holds a value that a tenant entered or sent, such as a file's name.
- The event is written in the transaction of the change (`record`, [`horizon.modules.audit.api`](../../backend/src/horizon/modules/audit/api.py)), so both are kept or neither is. A request that changes nothing, such as a repeated one, leaves no event. `deactivate-user`, `remove-member` and `set-member-roles` are the exception to both: their change in Keycloak is not in the transaction, so a failure can leave it without its event, and a repeated command records again (§2, §3).
- A service that changes state takes the actor as a required argument: a user (the token's subject), the system (the workflow's id) or an operator (the command). A route other than a `GET`, and every workflow activity, declares the actions it may record, or why it records none (`horizon.core.auditing`). A test fails for one that declares nothing.
- Append-only: `api_rt` may insert and read, `worker_rt` may only insert. No runtime role may update, delete or truncate, on the table or on a partition.
- Tamper evidence ([#213](https://github.com/VoryxalSoftworks/project-horizon/issues/213)): a change made with the owner's or an administrator's credentials can be detected.
  - Each tenant's events of a UTC day form a hash chain. An event's hash covers every column, in a versioned encoding (`horizon.modules.audit.domain.chain`). The chain starts at the previous day's digest, or at the tenant's genesis value on its first day, and adds the events in key order. The first day is the earlier of the first event's day (its `tenant.created`) and the first digest's day, so deleting the first days' events does not move it. Its last value is the day's digest.
  - The chain is computed when the day is sealed, not when an event is written, so a write waits for no other transaction. A day is sealed once it is over and an hour has passed, as events are timed at their insert and may commit a little later. A day without events still gets a digest.
  - The audit worker (`audit_rt`, which only reads the log) writes each digest once to its own bucket, under Object Lock in compliance mode until the end of the day's month plus five years, as long as the log keeps it. The object holds the previous digest, the count and each event's id and hash: references only. The audit worker's policy refuses a put without a compliance lock. On OCI, which has no per-object lock, a retention rule on an unversioned bucket refuses overwrites and deletes for five years and a month from the seal; until an operator locks the rule (`audit_retention_lock_at`), a tenancy administrator can still remove it.
  - A check recomputes a period from the log and compares it with the digests. It names the tenant, the day and the event of each finding: `changed`, `missing`, `added`, `chain` (a digest that does not follow the previous one), `no-digest`, `rewritten` (a digest's key written again). Runbook: [audit integrity](../04-operations/audit-integrity.md).
  - Every day at 01:15 UTC the scheduler (ADR-0020) starts one workflow per tenant (`daily-audit`), which seals the closed days and checks the last 35. It runs on a queue of its own, `horizon-audit`, whose worker has the audit worker's credentials; besides reading the log, that role only records which run a tenant grant drives (`platform.grant_runs`). A missing seal, a missing check and any finding raise an alert (`infra/observability/alerts/audit.yaml`). For a missed day or a longer period, operators run `admin audit-seal` and `admin audit-check`.
- Tenant admins, and no other role, read their tenant's log at `GET /v1/audit-events`. Later: a screen, an export, and streaming to the customer's SIEM (Phase 3).
- The IP is the connection's. Behind a proxy, it is the one the proxy reports, only when the proxy's address is in `FORWARDED_ALLOW_IPS` (uvicorn). An environment with a gateway sets this to the gateway's addresses, never to `*` where pods can be reached another way. Without it, events hold the gateway's address.

## 11. Compliance roadmap

| Milestone | Target |
|---|---|
| Security policies, risk register, vendor management, access reviews | Phase 0 |
| External pen test | Before first paying customer |
| LGPD programme (DPO, RoPA, DPA template, sub-processor list) | Phase 1 |
| SOC 2 Type I | Phase 2 |
| SOC 2 Type II, ISO/IEC 27001 | Phase 3 |
