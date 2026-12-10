# 08 · Multi-tenancy & Security

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-09 |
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
    KC -- "access token (JWT, 5 min)<br/>refresh token (rotating)" --> W
    W -- "Bearer JWT" --> API["api"]
    M["Machine client / integrations"] -- "API key → token exchange" --> API
```

- **Keycloak** ([ADR-0011](../02-adr/0011-keycloak-identity.md)) runs in our cluster, so identity data stays in-region and SSO is not priced per connection.
- Each tenant is a Keycloak **organization** with its own identity-provider links, email domains and policies (MFA required, session length).
- **SSO** (SAML 2.0 / OIDC) in all tiers; **SCIM 2.0** provisioning in Phase 2.
- **MFA** (TOTP / WebAuthn) mandatory for local accounts; delegated to the IdP for SSO users.
- Tokens: short-lived access tokens (5 min) with `tenant_id`, `user_id`, roles; rotating refresh tokens; revocation on user deactivation propagates within 5 minutes.
- **API keys** for machine access: scoped (read / write, modules), stored hashed (Argon2id), shown once, expiring by default after 12 months. Bridge Agents use **mTLS client certificates** instead ([integrations §3](03-integrations.md#3-bridge-agent)).
- **Support access** by Horizon staff: time-boxed (max 4 h), approved by a tenant admin through an in-app request, read-only by default, fully audited, and visible to the tenant.

## 3. Authorization

Two dimensions: **what** you can do (roles → permissions) and **where** you can do it (data scopes).

| Role (default) | Can |
|---|---|
| Tenant admin | Manage users, SSO, connectors, billing; no plan editing unless also a planner |
| Planning admin | Configure hierarchies, forecast configs, S&OP templates, policies |
| Demand planner | Edit `statistical` overrides, `consensus`; manage events |
| Supply planner | Inventory policies, recommendations |
| Contributor | Edit specific input measures (for example `sales_input`) within a data scope; comment |
| Approver | Approve stages and publish plans |
| Viewer | Read |

- **Data scopes** restrict any permission to a set of hierarchy nodes, for example "Contributor on `sales_input` for location region = South, channel = Key Accounts".
- Permissions are evaluated in the `identity` module's policy engine (a pure function: user, action, resource, scope → allow / deny + reason), used by the API, workers, copilot tools and the grid query compiler (which injects scope filters into every query).
- Stage-based permissions: the S&OP stage can narrow edit rights (for example `sales_input` is editable only during demand review).

## 4. Tenant isolation

Isolation is enforced in **two independent layers**, so one bug cannot cause a leak on its own.

| Store | Layer 1 (application) | Layer 2 (infrastructure) |
|---|---|---|
| PostgreSQL | Repository base class requires a `TenantContext`; every query is built with it | **Row-level security** on all tenant tables: `USING (tenant_id = current_setting('app.tenant_id')::uuid)`. The app role is `NOBYPASSRLS`. `SET LOCAL app.tenant_id` per transaction, from the authenticated context. |
| ClickHouse | Query compiler injects `tenant_id = {param}` in every query; no raw SQL accepted from callers | A **row policy** on every tenant table (`USING tenant_id = toUUID(getSetting('SQL_tenant_id'))`), with the custom setting sent on each query by the query layer, so a missing filter returns nothing instead of everything |
| S3 | Paths built only from `TenantContext` | IAM session policies limit each job to `tenant={id}/*`; per-tenant **KMS keys**, so decryption fails outside the tenant's key grant |
| Redis | Key prefix `t:{tenant_id}:` mandatory in the cache helper | Separate logical DBs are not used; isolation relies on the helper plus short TTLs; no tenant data that is not cache |
| Temporal | Workflow IDs and search attributes include `tenant_id`; activities re-create `TenantContext` from the workflow input | Payload **encryption codec** with the tenant's data key, so Temporal Cloud stores only ciphertext |
| Logs / traces | `tenant_id` attribute on every span and log; no row-level business data logged | Log pipeline redaction rules for known sensitive fields |

**Continuous verification:**
- An automated **cross-tenant test suite** creates two tenants and tries every API endpoint and copilot tool with the other tenant's IDs; any non-404 fails the build.
- A nightly job in staging checks that RLS is enabled on every table that has a `tenant_id` column.

## 5. Network security

- Public entry only through **CloudFront + AWS WAF** (managed rule sets, rate limiting, geo rules if a tenant asks) → ALB.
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

- **Envelope encryption**: tenant KMS keys wrap data keys; keys rotate yearly automatically.
- **Customer-managed keys (BYOK)** for dedicated deployments in Phase 3.
- Tenant offboarding includes **crypto-shredding**: the tenant's KMS key is scheduled for deletion after data deletion, which makes any leftover copy in backups unreadable.

## 7. Application security

- OWASP ASVS level 2 as the baseline for the web app and API.
- Pydantic validation on every input; output schemas; no dynamic SQL from user input (query compilers only).
- CSRF is not applicable to bearer-token APIs; strict CORS; CSP with nonces; `SameSite` cookies only for the Keycloak session.
- File uploads: size limits, type sniffing, parsed in an isolated worker pod with no network egress; XLSX formulas never evaluated; CSV injection protection on exports (prefix cells that begin with `=`, `+`, `-`, `@`).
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

- The `billing` module records meters ([pricing §5](../00-product/pricing-and-packaging.md#5-what-the-platform-must-meter)) in PostgreSQL from events (copilot questions) and daily snapshot jobs (active series, storage).
- **Entitlements** (features, limits) are resolved by `tenancy.entitlements(tenant)` and cached for 60 s. Features are gated in the API (authoritative) and in the UI (presentation only).
- **Fair-use protection**: per-tenant concurrency limits on forecast runs and exports, per-user API rate limits (token bucket in Redis), Ray resource quotas per tenant.

## 10. Audit log

- Every security-relevant and plan-relevant action is written to `audit.event`: who, what, when, where (IP, user agent), before / after references, correlation ID.
- Append-only (no UPDATE / DELETE grants), hash-chained per tenant per day; daily digest stored in S3 with Object Lock (compliance mode) so tampering is detectable.
- Visible to tenant admins in the UI, exportable, and streamable to the customer's SIEM (Phase 3).

## 11. Compliance roadmap

| Milestone | Target |
|---|---|
| Security policies, risk register, vendor management, access reviews | Phase 0 |
| External pen test | Before first paying customer |
| LGPD programme (DPO, RoPA, DPA template, sub-processor list) | Phase 1 |
| SOC 2 Type I | Phase 2 |
| SOC 2 Type II, ISO/IEC 27001 | Phase 3 |
