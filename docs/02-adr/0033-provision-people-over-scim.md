# ADR-0033: Provision people over SCIM with a key that can only end and restore access

| | |
|---|---|
| **Status** | Accepted, amended by [ADR-0035](0035-take-roles-away-by-scim-groups.md) (groups). Amends [ADR-0024](0024-api-keys-as-a-second-credential.md) §5; extends [ADR-0023](0023-identity-worker.md) and [ADR-0032](0032-sign-in-through-a-tenants-own-provider.md) |
| **Date** | 2026-12-29 |
| **Deciders** | Recorded in [#134](https://github.com/VoryxalSoftworks/project-horizon/issues/134) |
| **Related** | [08 §2.2](../01-architecture/08-multi-tenancy-and-security.md#22-provisioning-by-a-tenants-own-directory-scim) · [09 §4](../01-architecture/09-api-design.md#4-bulk-data-endpoints) · [Customer provisioning](../04-operations/customer-provisioning.md) |

## Context

Somebody whom the company removes at its provider keeps a session of Horizon for up to 10 hours (ADR-0032), and a member with a Horizon password keeps their access. Directories such as Entra ID and Okta say who left over SCIM 2.0 (RFC 7643, 7644).

Keycloak refuses a first sign-in through a provider when the address already has an account. An account made in advance would therefore lock its person out, unless it is linked to the provider's `sub`, which SCIM does not send.

## Decision

1. **SCIM never makes an account.** It keeps the company's list of people in `tenancy.scim_users`. The account is made at the first sign-in, as before.
2. **The API writes, the identity worker acts.** The API never asks Keycloak, so no answer or delay tells whether an address has an account elsewhere. A change of somebody's access makes a row of `core.due_work` due in the same transaction, and the scheduler starts the worker: nothing is lost, and a burst is one run.
3. **The credential is an API key with `scim.provision` alone.** This is the one exception to "a key never manages users". No role holds the permission, and only who holds `users.manage` and `sso.manage` makes such a key.
4. **SCIM never gives a role.** A leaked key can lock people out and let them back in, and gives nobody more rights.
5. **It touches only this tenant's members**, at addresses of proven domains. A member of another tenant too is removed from this one, never disabled.
6. **It ends a Horizon password's access too**, but never that of the tenant's last admin. That is recorded, the person reads as `active: true`, and it is tried again daily.
7. **SCIM lets back in only whom SCIM shut out.** A mark on the row says so. It is written before the account is disabled, and an operator's deactivation or the removal of a domain clears it.
8. **`DELETE` disables and forgets.** The account stays, so that what the person did keeps its author. Erasing a person is `user-delete`.
9. **An address is not a person.** Somebody deleted and added again gets their account back only with the same `externalId`, of which a deleted row keeps the SHA-256. A new employee with an old address never gets the old account.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Make the account in Keycloak when a person is provisioned | Their first sign-in would be refused, or an account would be linked by its address alone |
| A Keycloak extension for SCIM | A Java build of our own, one endpoint for the realm and not for a tenant, and no last-admin rule |
| OAuth client credentials instead of a key | A Keycloak client per tenant, made by a process that may create clients. Entra ID and Okta take a bearer key |
| A credential kind of its own | The key's storage, expiry, revocation, limits and audit already are what it needs |
| Apply groups at once, giving roles too | A leaked key could make somebody an admin. The provider's signed word gives roles, at a sign-in |

## Consequences

- **Positive:** a person who leaves is out about 30 seconds after the directory says so, and at most 5 minutes more with a token already issued. The realm, its clients and their roles do not change.
- **Negative:** the answer comes before the change is made. `active: false` means "asked for" until the worker is done. Measured with a local Keycloak: 400 people shut out in 19 seconds, which makes about 8 minutes for the 10,000 of the limit.
- **Negative:** somebody inactive who never signed in, and whom the provider still admits, is caught by the daily run, not at once.
- **Negative:** somebody deleted who never signed in leaves nothing to compare. If the provider admits them, they come in as somebody not provisioned.
- **Negative:** whoever holds the key can lock out everybody but the last admin with a Horizon account.
- **Negative:** a new employee with the address of an earlier one cannot come in until an operator frees it (`user-delete`): the address still has an account.
- **Negative:** a member who came through the provider and belongs to another tenant too is signed out and not removed, since Keycloak would delete the account. Only an operator can make such a member.
- **Negative:** a person is found by address. If the directory sends another address than the one the provider signs them in with, SCIM reaches nobody.
- **Follow-ups:** groups (`p2-scim-groups`), the screen and a reminder before the key ends (`p2-scim-settings-screen`), a trial with real directories (`p2-scim-real-providers`).
