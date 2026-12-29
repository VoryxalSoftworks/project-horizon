# Incident Response

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-09 |
| **Related** | [Observability & reliability](../01-architecture/12-observability-and-reliability.md) · [SECURITY.md](../../SECURITY.md) |

---

## 1. Severity levels

| Severity | Definition | Examples | Response |
|---|---|---|---|
| **SEV1** | Data breach or suspected cross-tenant exposure; platform down for all tenants; data loss | Tenant A sees tenant B's data; production database unavailable | Page immediately, 24×7; incident commander within 15 min; status page within 30 min |
| **SEV2** | Major feature down for many tenants, or a critical deadline missed | Monday forecast runs failing; grid unusable; SSO login failing | Page during extended hours (07:00–22:00 BRT) and on weekends before Monday cycles; response within 30 min |
| **SEV3** | Degraded feature, workaround exists, or single tenant affected | One connector failing; slow exports | Next business day |
| **SEV4** | Cosmetic, no customer impact | Typo, minor UI glitch | Backlog |

**Any suspected cross-tenant data exposure is SEV1 until proven otherwise.**

## 2. Roles

| Role | Responsibility |
|---|---|
| Incident commander (IC) | Owns the incident, coordinates, decides; does not debug |
| Operations lead | Investigates and mitigates |
| Communications lead | Status page, customer messages, internal updates every 30 min (SEV1) / 60 min (SEV2) |
| Scribe | Timeline in the incident channel |

In a small team one person may hold several roles, but never IC + operations lead in a SEV1.

## 3. Process

1. **Detect:** alert, customer report or internal discovery → open an incident in the incident channel with the `/incident` command.
2. **Triage:** set severity, assign IC.
3. **Mitigate first:** roll back, disable the feature flag, scale, or fail over. Root cause comes later. A platform admin turns a flag off for one tenant in the [admin console](../01-architecture/09-api-design.md#the-internal-admin-console), followed within 60 seconds; for every tenant it takes a release.
4. **Communicate:** status page and affected tenant admins (PT-BR and EN templates).
5. **Resolve:** confirm recovery against SLIs.
6. **Learn:** blameless post-incident review within 5 business days for SEV1 / SEV2, with action items tracked to completion.

## 4. Security incidents and LGPD

- Follow the security incident runbook: contain, preserve evidence (CloudTrail, audit log, access logs), assess the scope of data affected.
- Legal and the DPO (Encarregado) are involved from the first hour.
- Affected customers (controllers) are notified without undue delay with the information they need to meet their own obligations, including notification to the ANPD and data subjects where required.
- Post-incident: external forensic review if customer data was accessed.

## 5. On-call

- Phase 1: founding engineers in a weekly rotation; Monday early-morning coverage for forecast runs.
- Phase 3: a formal rotation with compensation, a secondary on-call, and handover notes.
- Every page must be actionable and have a runbook. Pages without action are fixed or removed within one sprint.
