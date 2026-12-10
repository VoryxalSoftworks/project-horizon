# ADR-0011: Keycloak for identity and SSO

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-09 |
| **Related** | [Security §2](../01-architecture/08-multi-tenancy-and-security.md#2-identity) |

## Context

B2B customers expect SSO (SAML / OIDC with Entra ID, Google Workspace, Okta), MFA, and later SCIM provisioning. Identity data should stay in-region. SSO is a feature of every tier, so per-connection pricing from identity vendors would hurt margins on small tiers.

## Decision

Run **Keycloak** (current LTS-equivalent major) in our EKS cluster, backed by Aurora, with one realm per environment and one **organization** per tenant. The application uses standard OIDC; nothing in application code depends on Keycloak-specific APIs except the tenant-provisioning adapter, which is isolated behind an interface.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Auth0 / Okta CIAM | Excellent developer experience; per-user and per-enterprise-connection pricing becomes significant; data residency options limited or costly |
| WorkOS | Very good B2B SSO / SCIM; per-connection pricing; data outside Brazil |
| AWS Cognito | Cheap, in-region; weaker B2B multi-organization features and SAML ergonomics |
| Build our own | Security risk; not differentiating |

## Consequences

- Positive: no per-connection fees; data in-region; full control of login flows and branding.
- Negative: we operate and patch an identity system (security-critical). Mitigations: follow upstream releases within 14 days for security fixes, run it behind WAF, monitor admin events, keep it in its own namespace with strict network policies.
- Revisit if identity operations cost more than about one engineer-week per quarter.
