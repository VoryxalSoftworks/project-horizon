# ADR-0023: Change tenants' members through a worker that alone holds a Keycloak credential

| | |
|---|---|
| **Status** | Accepted. Amended in [#307](https://github.com/VoryxalSoftworks/project-horizon/issues/307): the operator job of `set-member-roles` holds the members client's secret too. Extended in [#511](https://github.com/VoryxalSoftworks/project-horizon/issues/511): the worker compares each tenant's list of members daily. Extended by [ADR-0032](0032-sign-in-through-a-tenants-own-provider.md): the client holds `manage-identity-providers` too |
| **Date** | 2026-12-23 |
| **Related** | [ADR-0011](0011-keycloak-identity.md) · [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) · [ADR-0021](0021-operator-tenant-context.md) · [08 §2 to §4](../01-architecture/08-multi-tenancy-and-security.md#2-identity) · issue [#77](https://github.com/VoryxalSoftworks/project-horizon/issues/77) |

## Context

A tenant admin invites users, changes their roles and removes them. All three are changes in Keycloak, whose admin roles for them (`manage-users`, `manage-organizations`) reach every user and organization of the realm. Whoever holds them can disable any user, or give any user a role such as `tenant-admin`. Until now only the operator job held such a credential, and api and worker pods refuse to start with it (08 §2).

ADR-0021 refused a tenant admin route that calls Keycloak from the api pods, and left this follow-up: the admin acts in the context of their own token, and the change goes "through a queue or a privileged worker, without the api pods holding the credential".

## Decision

**A worker of its own makes the changes.** The api checks the caller, records the change in the tenant's tables and starts a workflow on the queue `horizon-identity`. The identity worker, which serves only that queue, makes the change in Keycloak and records how it ended.

- **Credential.** A second confidential client, `horizon-members`, with the `realm-management` roles `manage-organizations`, `view-organizations` and `manage-users`. Its secret (`HORIZON_KEYCLOAK_MEMBERS_SECRET`) is mounted in this worker and in the operator job of `set-member-roles`, which `horizon-provisioner` may not do since [#307](https://github.com/VoryxalSoftworks/project-horizon/issues/307), and nowhere else. The api, the gateway and every other worker refuse to start with it, and this worker refuses the operator's.
- **Database role.** `identity_rt` writes `tenancy.members`, ends the changes, inserts audit events and records grant runs. It reads nothing else. The api only reads members and inserts changes.
- **What it trusts.** The workflow's input is a signed tenant grant and a change id. The tenant comes from the grant. Before it writes, the worker checks with Keycloak that the target belongs to that tenant's organization, and to no other when roles change.
- **Keycloak has the last word.** `tenancy.members` is what the api can show, since it cannot ask Keycloak. No permission is decided from it. Since #511 the worker also compares the list with Keycloak once a day for each tenant, started by the scheduler with a grant for that tenant, and corrects the list, never Keycloak ([08 §2](../01-architecture/08-multi-tenancy-and-security.md#2-identity)). It needs no other permission of the realm or of the database.

**An invitation makes an account without roles.** The worker creates the account, adds it to the organization as an unmanaged member and has Keycloak mail a link, valid for 3 days and usable once, that confirms the address and sets the password. The invitee's token then names the tenant and opens nothing but `GET /v1/me` and the route that accepts. Accepting grants the roles. No password or link passes through our API, database or workflows, and no route takes a request without a verified token.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| The api calls Keycloak | Changes are done when the request answers | The pods that face the internet hold a realm-wide admin credential | Refused by ADR-0021 |
| An existing worker holds the credential | No new process or database role | Every workload of that worker, uploads included, runs next to it | Widens who can reach the credential |
| Keycloak's own organization invitation | The mail names the organization; no account before it is accepted | An account that registers through it is a *managed* member: removing it deletes the account. Tried on 26.8.2 | A removal must not delete a user |
| Our own mail with our own token | The mail can say anything | A route without a signed-in caller, and a second way to prove an address, next to Keycloak's | More to attack, for a better mail |

## Consequences

- **Positive:** tenant admins manage their members, and each change is in their audit log with who asked and who made it. The api pods hold no Keycloak credential.
- **Negative:** a process that runs all the time holds a credential that reaches every user of the realm; before, only one-off jobs did. It takes no input from the internet and acts only under a grant, but Keycloak itself does not limit it to a tenant.
- **Negative:** the api issues the grants, so an api pod that is taken over can ask this worker for a change in any tenant, such as a new `tenant-admin`. It is audited in that tenant. Before, it could already start any other tenant workflow.
- **Negative:** changes are asynchronous, and the mail does not name the tenant.
- **Personal data:** a removed member's row is deleted and a finished change forgets its address. A change whose workflow was lost forgets it at the tenant's next change.
- **Lockout:** the worker refuses to take a tenant's last tenant admin ([#260](https://github.com/VoryxalSoftworks/project-horizon/issues/260), [08 §3](../01-architecture/08-multi-tenancy-and-security.md#3-authorization)).
- **Limits:** roles belong to the account, not to the organization (08 §3), so an address with an account in another tenant cannot be invited.
- **Follow-ups:** narrow this credential with Keycloak's fine-grained admin permissions, as [#307](https://github.com/VoryxalSoftworks/project-horizon/issues/307) did for `horizon-provisioner`; the screens ([#86](https://github.com/VoryxalSoftworks/project-horizon/issues/86)). Revisit if roles become a property of the membership.
