# Keycloak realm

`horizon-realm.json` is the realm `horizon`, the same on every environment ([ADR-0011](../../docs/02-adr/0011-keycloak-identity.md), [08 §2](../../docs/01-architecture/08-multi-tenancy-and-security.md#2-identity)). It holds no organizations or secrets, and no users but the service account of `horizon-admin`.

| Part | Setting |
|---|---|
| Organizations | On: one per tenant, with the tenant id in the attribute `tenant_id` ([#192](https://github.com/VoryxalSoftworks/project-horizon/issues/192) creates them) |
| `horizon-web` | Public client: Authorization Code + PKCE S256 only; no password grant, implicit flow or service account. Emits the audience `horizon-api` and the claim `tenant_organizations` (the user's organizations with their attributes). Name and e-mail only on request (optional scopes) |
| `horizon-api` | Bearer-only: the audience of access tokens, and the client roles of 08 §3 |
| `horizon-admin` | Confidential, service account only: the API's client for the admin API, to read members' organizations and set their roles of `horizon-api` (`PUT /v1/members/{user_id}/roles`). Its account holds only `view-users`, `manage-users`, `view-clients` and `view-organizations` of `realm-management`, and its tokens carry the admin API's audience (`kc-admin-api` scope). Keycloak makes its secret on import; each environment stores it as `HORIZON_KEYCLOAK_ADMIN_CLIENT_SECRET`, and locally `make up` sets a synthetic one (`tools/keycloak_local.py`) |
| Tokens | RS256; access 5 min; refresh tokens rotate and can be used once |
| Login | Browser flow `horizon browser`: password, then OTP for `tenant-admin` (set up at first sign-in) and for anyone who set it up; brute-force protection on |
| Events | Login and admin events kept 30 days |

Redirect URIs are the local web app's; each environment adds its own when it is provisioned ([#90](https://github.com/VoryxalSoftworks/project-horizon/issues/90)).

Locally, Compose imports the file on start when the realm is missing (`--import-realm`). CI starts Keycloak before the checkout, so the integration tests import the same file through the admin API (`backend/tests/core/http/keycloak_support.py`).
