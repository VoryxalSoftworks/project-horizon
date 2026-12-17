# Keycloak realm

`horizon-realm.json` is the realm `horizon`, the same on every environment ([ADR-0011](../../docs/02-adr/0011-keycloak-identity.md), [08 §2](../../docs/01-architecture/08-multi-tenancy-and-security.md#2-identity)). It holds no users, organizations or secrets.

| Part | Setting |
|---|---|
| Organizations | On: one per tenant, with the tenant id in the attribute `tenant_id` ([#192](https://github.com/VoryxalSoftworks/project-horizon/issues/192) creates them) |
| `horizon-web` | Public client: Authorization Code + PKCE S256 only; no password grant, implicit flow or service account. Emits the audience `horizon-api` and the claim `tenant_organizations`: the organization of the request's `organization` scope with its attributes (`organization:<alias>` names one, `organization` the one chosen, `organization:*` all of them, which the API refuses for a user of several). Name and e-mail only on request (optional scopes) |
| `horizon-api` | Bearer-only: the audience of access tokens, and the client roles of 08 §3 |
| Tokens | RS256; access 5 min; refresh tokens rotate and can be used once |
| Login | Browser flow `horizon browser`: password, then OTP for `tenant-admin` (set up at first sign-in) and for anyone who set it up; brute-force protection on. Within the SSO session, a request with an `organization` scope goes through Keycloak's organization step instead of the password: a user of several organizations picks one on Keycloak's selection page, or `organization:<alias>` names it. The step runs only once a user is set, which at that point only the session cookie does; the realm checks it with the role `default-roles-horizon`, which every user holds. A user without that role gets no organization step: the password form, and with the plain `organization` scope no choice, so a token the API refuses (fail closed). No one sees a user's organizations before their password, and a forced re-authentication (`prompt=login`, an expired `max_age`) still goes through the password and OTP. A changed realm needs the local realm deleted and imported again |
| Events | Login and admin events kept 30 days |

Redirect URIs are the local web app's; each environment adds its own when it is provisioned ([#90](https://github.com/VoryxalSoftworks/project-horizon/issues/90)).

Locally, Compose imports the file on start when the realm is missing (`--import-realm`). CI starts Keycloak before the checkout, so the integration tests import the same file through the admin API (`backend/tests/core/http/keycloak_support.py`).
