# ADR-0032: Sign in through a tenant's own identity provider, for proven domains only

| | |
|---|---|
| **Status** | Accepted, extended by [ADR-0033](0033-provision-people-over-scim.md) (SCIM). Extends [ADR-0023](0023-identity-worker.md): `horizon-members` also connects tenants' providers |
| **Date** | 2026-12-28 |
| **Deciders** | Recorded in [#37](https://github.com/VoryxalSoftworks/project-horizon/issues/37) |
| **Related** | [ADR-0011](0011-keycloak-identity.md) · [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) · [08 §2, §3](../01-architecture/08-multi-tenancy-and-security.md#21-sign-in-through-a-tenants-own-provider) · [Customer SSO](../04-operations/customer-sso.md) |

## Context

Customers want their people to sign in with the company's account, over OIDC or SAML, with roles from the company's groups. Keycloak federates, but one realm serves every tenant, so a provider that one tenant controls must never reach another tenant.

Keycloak 26.8.2 does not guarantee that alone. Tried with the realm file and a second realm as the customer's provider: with a domain on the organization, a provider that asserts an address of another domain still gets an account made and a token, which only lacks the organization. A SAML provider that sends no name makes Keycloak show a page where the person types any address. A role stays with an account once the rule that gave it is deleted. Deleting a connection leaves accounts that can never sign in again.

## Decision

1. **One connection per tenant, with the tenant's slug as its alias.** The API refuses a token whose `idp` is not the alias of its organization. The check compares two claims and calls nothing.
2. **A domain is proven by a DNS TXT record** before a connection is switched on, and belongs to one tenant: Keycloak refuses one that another organization has.
3. **OIDC accepts only addresses of the proven domains**, before any account is made. For Google the check is on `hd`, which Google vouches for: a consumer account can have a company's address.
4. **SAML has no such filter.** An account made for another address opens nothing. The identity worker deletes it, daily and when an invitation of the tenant meets it, unless it has a password or a second factor of its own.
5. **OIDC only for providers whose addresses Horizon builds**: Entra ID, Google and Okta. Keycloak calls an OIDC provider itself, so a free address would let a tenant aim it at our network. Any other provider uses SAML, which the browser carries.
6. **With pairs of group and role, groups decide every role at every sign-in.** Each role has a rule, and one that nothing matches when no group gives it. Without pairs, tenant admins give roles in Horizon; when the last pair goes, so do the roles that groups gave.
7. **A tenant keeps an admin with a Horizon account.** One who comes through the provider does not count. So somebody can always sign in with a password and correct the connection.
8. **The API seals the client secret** under the tenant's key and cannot read it. The identity worker hands it to Keycloak and deletes our copy.
9. **A removed domain takes its people along.** Keycloak looks at the domain at a first sign-in only, so the worker signs those accounts out and disables them.
10. **Nobody edits their own address in Keycloak.** Otherwise somebody whose SAML provider sent none could type one. An admin, or `user-correct`, changes it.
11. **A connection is switched off, never deleted,** and its provider cannot change once somebody came through it.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| An extension of Keycloak that refuses foreign addresses in the sign-in flow | A Java build and an image of our own to maintain, to prevent an account that opens nothing |
| Any OIDC issuer, checked to be public | The name can point somewhere else after the check, and Keycloak resolves it again at each sign-in |
| Asking for the address first and picking the provider by its domain | Two pages for everybody who signs in with a password, and it tells anybody which companies use SSO |
| Linking an existing account by its address | The account's second factor would be skipped from then on ([#194](https://github.com/VoryxalSoftworks/project-horizon/issues/194)) |
| A client of its own for connections | The same process would hold both, and `manage-users` already reaches every account |

## Consequences

- **Positive:** a provider's reach ends at its tenant, by rules in Keycloak and by a check in the API that does not depend on them.
- **Negative:** who administers the provider decides who enters that tenant and with which role, `tenant-admin` included.
- **Negative:** somebody removed at the provider keeps an open session for up to 10 hours, unless the company provisions its people over SCIM ([ADR-0033](0033-provision-people-over-scim.md)). `deactivate-user` ends it at once.
- **Negative:** a SAML provider can occupy an address of nobody's account, over and over, until the daily deletion. Another tenant cannot invite that address meanwhile.
- **Negative:** `horizon-members` gains `manage-identity-providers`, for the whole realm. It still cannot change the realm, its flows or its clients.
- **Negative:** Keycloak keeps the client secrets in its own database.
- **Negative:** a member who has a Horizon password goes on with it: their address is refused at the provider's sign-in.
- **Scale:** the median sign-in took 93 ms with one connection in the realm and 98 ms with 500, each with 7 rules, on a developer's PC.
- **Follow-ups:** a trial with a real Entra ID directory and a real Google Workspace; the settings screen and the reminder before a secret or a certificate ends; moving a member with a password to the provider.
