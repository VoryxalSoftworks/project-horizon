# ADR-0021: Let operator commands make the tenant context they act for

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md), amended by [ADR-0026](0026-close-a-tenant-before-erasing-it.md), [ADR-0027](0027-answer-data-subjects-with-operator-commands.md) and [ADR-0031](0031-platform-admins-and-the-admin-console.md) |
| **Date** | 2026-12-17 |
| **Deciders** | Recorded in [#195](https://github.com/VoryxalSoftworks/project-horizon/issues/195) |
| **Related** | [08 §2, §4.1, §10](../01-architecture/08-multi-tenancy-and-security.md#41-where-the-tenant-context-comes-from) · [ADR-0011](0011-keycloak-identity.md) · [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) · [#195](https://github.com/VoryxalSoftworks/project-horizon/issues/195) |

## Context

A `TenantContext` can be made in three places, each from a verified credential of the tenant (08 §4.1): the access token, the Bridge Agent's certificate and the workflow grant. Tenant provisioning binds a tenant being created without making a context.

Ending a user's access (#195) changes Keycloak and records the change in the audit log of each tenant concerned. Writing a tenant's audit log needs its context. The change itself needs Keycloak's admin API, with the role `manage-organizations` and permission to manage users. Both are realm-wide: whoever holds them can disable any user and change any organization's `tenant_id`, which is what the API binds a request to. That is why the provisioning client's secret is held only by the operator job, and api and worker pods refuse to start with it.

## Decision

Operator commands are a fourth, narrow place that makes a tenant context. `horizon.core.operator.operator_context(tenant_id)` makes the context of a tenant an operator command acts for. Only `horizon.entrypoints.admin` may import it: the import-linter contract `operator-context-guarded` enforces it for static imports under `backend/src`.

What vouches for the tenant id is the operator's own access, not a credential of the tenant. The command runs as a one-off operator job with the platform's database and Keycloak admin credentials. Every change it makes is recorded with an operator actor.

It serves `deactivate-user` and `remove-member` (#195), and every other command of `horizon.entrypoints.admin` that acts for an existing tenant (`set-plan`, the billing and retention enrolments, `projection-redrive`). `remove-member` acts only on a tenant that an organization in Keycloak names; `deactivate-user` takes its tenants from the user's organizations. `set-member-roles` (#12) changes only a user whose one organization names the tenant; unlike the other two it can raise a user's privileges, up to `tenant-admin` of that tenant.

Like the other three places, the guard is the import contract plus review: application services take a context, or a function that makes one, and cannot tell where it came from.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| A tenant admin route (`DELETE /v1/members/{id}`), context from the admin's token | No new place makes a context | api pods hold a realm-wide Keycloak admin credential: a compromised pod could disable any user of any tenant. It also takes the remove route from user invitations | Widens the blast radius of the api pods |
| Audit in Keycloak only (admin events) | No change to 08 §4.1 | Kept 30 days, outside the tenant's audit log (08 §10), invisible to the tenant's admins | Does not meet the audit requirement |
| Reuse `horizon.core.provisioning` | No new module | It binds only a tenant being created, with no context; using it for existing tenants breaks its guarantee | Blurs a guard that is meant to stay narrow |

## Consequences

- **Positive:** revocation is audited in the tenant's own log, and the Keycloak admin credential stays in the operator job.
- **Negative:** a fourth place makes a context, from an id an operator typed. The operator client manages every member of the realm's default group `horizon-users`, which every new user joins. Fine-grained admin permissions ([#307](https://github.com/VoryxalSoftworks/project-horizon/issues/307)) keep it from creating users, resetting passwords and mapping roles such as `tenant-admin`, but Keycloak cannot separate disabling a user from deleting them, changing their e-mail and second factor or linking an identity provider (08 §2). `set-member-roles` therefore runs as the client `horizon-members` ([ADR-0023](0023-identity-worker.md)), which can map roles and create users. Both credentials stay out of the api pods, and the realm's admin events record its changes. A wrong id writes an event to the wrong tenant's log. It cannot read or change another tenant's business data, since the commands only remove a membership, disable a user, change the roles of a member of the tenant and record the event.
- **Follow-ups:** the tenant admin's own removal of a member (user invitations) acts in the admin's token context. It hands the Keycloak change to the operator side, through a queue or a privileged worker, without the api pods holding the credential. Revisit this ADR if operator commands start to read or change tenant business data.
