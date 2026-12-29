# ADR-0024: Accept API keys as a second credential of the API

| | |
|---|---|
| **Status** | Accepted. Amended by [ADR-0033](0033-provision-people-over-scim.md): one kind of key provisions people. Amends [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) |
| **Date** | 2026-12-23 |
| **Deciders** | Platform and security code owners |
| **Related** | [ADR-0011](0011-keycloak-identity.md) · [ADR-0021](0021-operator-tenant-context.md) · [Security §2, §4.1](../01-architecture/08-multi-tenancy-and-security.md#41-where-the-tenant-context-comes-from) · [API §3.7](../01-architecture/09-api-design.md#37-rate-limits) · [#399](https://github.com/VoryxalSoftworks/project-horizon/issues/399) · [#106](https://github.com/VoryxalSoftworks/project-horizon/issues/106) |

## Context

A customer's own systems (an ERP job, a BI tool) read forecasts and send data without a person at the keyboard. ADR-0016 lets the API's request middleware make a tenant context from one thing: a verified access token of a user. Security §2 drew keys as something a client exchanges for a token, stored with Argon2id. Nothing was built. Three questions follow:

- What proves the tenant of a request that carries a key?
- How is a key stored, and what does checking one cost?
- Does the client send the key itself, or trade it for a token first?

## Decision

1. **The request middleware accepts a second credential.** `Authorization: Bearer hzk_<tenant id>_<key id>_<secret>`. The prefix tells it from an access token, and each is only ever checked as what it is. `horizon.core.http.api_keys` joins the places that create a `TenantContext`.
2. **The tenant id in a key is a claim.** It only chooses where the key's record is looked up, under RLS, in that tenant's context. The context counts once the SHA-256 of the secret equals the stored one, compared in constant time, and the key is neither expired nor revoked. A key rewritten to name another tenant finds no record there. This is how the gateway treats enrolment codes ([ADR-0022](0022-agent-enrolment-and-agent-ca.md)). Every refusal is the same `401 unauthenticated`; the reason goes to the span only.
3. **SHA-256, not Argon2id.** A slow hash protects secrets that people choose. This one is 256 random bits, which no one can guess offline at any speed. A slow hash would cost tens of milliseconds and megabytes for each made-up key, so anyone could exhaust the API with them.
4. **The key is sent directly.** An accepted key is remembered for at most 30 seconds per process, so a busy client costs one read per half minute, and a revocation takes effect within that time.
5. **A key can do little.** It holds permissions, not roles: `data.read`, `data.ingest` and `forecast_runs.start`, chosen when it is made, and only ones its maker holds. It can never manage users, keys, billing or settings, so a leaked key cannot make another or widen itself. It lasts at most 12 months. A tenant has at most 20 working keys.
6. **A key belongs to the tenant, not to its maker.** It goes on working when the maker leaves, as an integration must. Its record names the maker, and what it does is audited under the key's id (`api_key`).

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Exchange the key for a short-lived token | The key travels rarely | Another endpoint, a signing key of our own or a Keycloak client per key, and refresh logic in every customer's script | TLS already protects the key, and a 30-second memory gives a faster revocation than a token's life |
| OAuth client credentials in Keycloak | A standard; one kind of token | One realm client per key, and an api process that may create clients, which ADR-0016 and security §2 keep out of it | The credential to manage the realm is worth more than the keys |
| Argon2id for the secret | The usual advice for passwords | Slow for us, no gain for a random secret, an easy way to overload the API | See decision 3 |
| Keys that act as the user who made them | Rights follow the person | An integration stops when a person leaves, and the audit log blames a person for a machine | See decision 6 |

## Consequences

- **Positive:** an integration needs one header. Permissions, RLS, rate limits, idempotency and the audit log apply to keys through the same code as to users, and the cross-tenant suite calls every route a key can hold with another tenant's key.
- **Negative:** a key is a long-lived bearer secret: whoever holds it can use it until it is revoked or expires. Few permissions, the expiry, the quick revocation, a rate limit per key and the audit log bound the damage. A made-up key costs one read by primary key and is counted by no rate limit, since its caller is unknown. Each process therefore reads at most four key records at once: a flood slows new keys down, not signed-in users or keys already remembered. Limits by address belong to the edge. Removing a member does not revoke the keys they made: the admins see the maker of each key and decide.
- **Follow-ups:** a screen for keys in the web app ([#400](https://github.com/VoryxalSoftworks/project-horizon/issues/400)). An allowlist of addresses per key, or a last-used time, if customers ask for them. Revisit the direct key if a customer's policy forbids long-lived secrets.
