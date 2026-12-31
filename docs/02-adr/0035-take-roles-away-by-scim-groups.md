# ADR-0035: Take roles away by SCIM groups, and leave giving them to the sign-in

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0033](0033-provision-people-over-scim.md) §4; extends [ADR-0032](0032-sign-in-through-a-tenants-own-provider.md) |
| **Date** | 2026-12-29 |
| **Deciders** | Recorded in [#591](https://github.com/VoryxalSoftworks/project-horizon/issues/591) |
| **Related** | [08 §2.2](../01-architecture/08-multi-tenancy-and-security.md#22-provisioning-by-a-tenants-own-directory-scim) · [09 §4.1](../01-architecture/09-api-design.md#41-scim) · [Customer provisioning](../04-operations/customer-provisioning.md) |

## Context

With pairs of group and role, the provider's groups decide every role of the people who come through it, at every sign-in (ADR-0032). Somebody who changes teams keeps the old role until then, for up to 10 hours. Directories say over SCIM 2.0 who is in which group as soon as they sync. ADR-0033 left groups out, and holds that a leaked key gives nobody a right.

## Decision

1. **The pairs stay the only mapping.** A pair names a group by its `externalId`, which is Entra ID's id, or by its name when it has none, as Okta's. The comparison is exact, as Keycloak's is.
2. **SCIM only takes a role away.** The identity worker takes a role from somebody who left a group of it and whom SCIM has in none of the others, and ends their sessions. The interface it has for this cannot give a role.
3. **Where SCIM does not know enough, the sign-in decides.** If a pair of the role names a group that SCIM never sent, only the sessions end. The same holds for a member of another tenant too, whose roles are both tenants'.
4. **Joining signs out,** when the group gives a role that the person does not hold. The next sign-in gives it, on the provider's signed word.
5. **A Horizon password keeps its roles.** Groups do not decide them, so the admin that a tenant keeps is never touched.
6. **What is begun is written first.** The role and the sign-out are in the identity provider and cannot share a transaction with the database. A mark says which roles are being taken. If the sign-out fails, the role is not put back, and the next attempt ends the sessions.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Give roles too | A leaked key could make somebody an admin |
| Only sign people out, and leave the role to the sign-in | The members list, the seats and the notices would go on with a role that somebody lost, and nothing would record its loss |
| Map groups to roles in SCIM itself | A second mapping beside the pairs, and two answers to one question |
| Groups of Keycloak | One more copy of the directory, and the realm's groups are not a tenant's |
| Compare everybody's roles with their groups after each change | Entra ID makes a group first and adds its members later: in between, everybody would lose the role |

## Consequences

- **Positive:** a change of teams reaches a role about 30 seconds after the directory says so, and at most 5 minutes more with an access token already issued. Whatever is taken by mistake comes back at the next sign-in.
- **Negative:** deleting or renaming a large group, or no longer pushing it, signs out everybody in it once.
- **Negative:** whoever holds the key can take the provider's roles from people until they sign in again, and read the names of groups.
- **Negative:** somebody in a group only through a nested one is not in what SCIM sends. Their role changes at a sign-in, as before.
- **Negative:** SCIM has no order of its own. If a directory's requests arrive in another order, the last one wins until the next full list or sign-in.
- **Follow-ups:** a trial with real directories (`p2-scim-real-providers`).
