# Keycloak realm

`horizon-realm.json` is the realm `horizon`, the same on every environment ([ADR-0011](../../docs/02-adr/0011-keycloak-identity.md), [08 §2](../../docs/01-architecture/08-multi-tenancy-and-security.md#2-identity)). It holds no organizations, secrets or users other than the provisioning client's service account.

| Part | Setting |
|---|---|
| Organizations | On: one per tenant, with the tenant id in the attribute `tenant_id` ([#192](https://github.com/VoryxalSoftworks/project-horizon/issues/192) creates them) |
| `horizon-web` | Public client: Authorization Code + PKCE S256 only; no password grant, implicit flow or service account. Emits the audience `horizon-api` and the claim `tenant_organizations` (the user's organizations with their attributes). Name and e-mail only on request (optional scopes) |
| `horizon-api` | Bearer-only: the audience of access tokens, and the client roles of 08 §3 |
| `horizon-provisioner` | Confidential client of tenant provisioning, client credentials only: its service account holds only `manage-organizations` and `view-organizations` of `realm-management`. Used by the operator command `create-tenant`, never by api or worker pods. The secret is set per environment as `HORIZON_KEYCLOAK_PROVISIONER_SECRET` |
| Tokens | RS256; access 5 min; refresh tokens rotate and can be used once |
| Login | Browser flow `horizon browser`: password, then OTP for `tenant-admin` (set up at first sign-in) and for anyone who set it up; brute-force protection on |
| Events | Login and admin events kept 30 days |

Redirect URIs are the local web app's; each environment adds its own when it is provisioned ([#90](https://github.com/VoryxalSoftworks/project-horizon/issues/90)).

Locally, Compose imports the file on start when the realm is missing (`--import-realm`), and `make up` sets the provisioner's synthetic local secret (`tools/keycloak_local.py`). CI starts Keycloak before the checkout, so the integration tests import the same file through the admin API (`tools/keycloak_local.py`, `backend/tests/core/http/keycloak_support.py`). A realm imported before `horizon-provisioner` existed lacks it: delete the local realm and restart Keycloak, or run `make reset`.
