# Keycloak realm

`horizon-realm.json` is the realm `horizon`, the same on every environment ([ADR-0011](../../docs/02-adr/0011-keycloak-identity.md), [08 §2](../../docs/01-architecture/08-multi-tenancy-and-security.md#2-identity)). It holds no organizations, secrets or users other than the service accounts of `horizon-provisioner` and `horizon-admin`.

| Part | Setting |
|---|---|
| Organizations | On: one per tenant, with the tenant id in the attribute `tenant_id` ([#192](https://github.com/VoryxalSoftworks/project-horizon/issues/192) creates them) |
| `horizon-web` | Public client: Authorization Code + PKCE S256 only; no password grant, implicit flow or service account. Emits the audience `horizon-api` and the claim `tenant_organizations`: the organization of the request's `organization` scope with its attributes (`organization:<alias>` names one, `organization` the one chosen, `organization:*` all of them, which the API refuses for a user of several). Name and e-mail only on request (optional scopes) |
| `horizon-api` | Bearer-only: the audience of access tokens, and the client roles of 08 §3 |
| `horizon-provisioner` | Confidential client of tenant provisioning, client credentials only: its service account holds only `manage-organizations`, `view-organizations` and `manage-users` of `realm-management` (`manage-users` reaches every user: it can disable them, end their sessions, create them, reset their credentials and map `horizon-api` roles, but not grant the realm's admin roles or impersonate). Used by the operator commands `create-tenant`, `deactivate-user` and `remove-member`, never by api or worker pods. The secret is set per environment as `HORIZON_KEYCLOAK_PROVISIONER_SECRET` |
| `horizon-admin` | Confidential, service account only: the API's client for the admin API, to read members' organizations and set their roles of `horizon-api` (`PUT /v1/members/{user_id}/roles`). Its account holds only `view-users`, `manage-users`, `view-clients` and `view-organizations` of `realm-management`, and its tokens carry the admin API's audience (`kc-admin-api` scope). Keycloak makes its secret on import; each environment stores it as `HORIZON_KEYCLOAK_ADMIN_CLIENT_SECRET`, and locally `make up` sets a synthetic one (`tools/keycloak_local.py`) |
| Tokens | RS256; access 270 s, so with the API's 30 s of clock skew a revoked user's access ends within 5 minutes; refresh tokens rotate and can be used once. Ending a user's sessions revokes their refresh tokens |
| Login | Browser flow `horizon browser`: password, then OTP for `tenant-admin` (set up at first sign-in) and for anyone who set it up; brute-force protection on. Within the SSO session, a request with an `organization` scope goes through Keycloak's organization step instead of the password: a user of several organizations picks one on Keycloak's selection page, or `organization:<alias>` names it. The step runs only once a user is set, which at that point only the session cookie does; the realm checks it with the role `default-roles-horizon`, which every user holds. A user without that role gets no organization step: the password form, and with the plain `organization` scope no choice, so a token the API refuses (fail closed). No one sees a user's organizations before their password, and a forced re-authentication (`prompt=login`, an expired `max_age`) still goes through the password and OTP. A changed realm needs the local realm deleted and imported again |
| Events | Login and admin events kept 30 days |

Redirect URIs are the local web app's; each environment adds its own when it is provisioned ([#90](https://github.com/VoryxalSoftworks/project-horizon/issues/90)).

Locally, Compose imports the file on start when the realm is missing (`--import-realm`), and `make up` sets the synthetic local secrets of the two clients (`tools/keycloak_local.py`). CI starts Keycloak before the checkout, so the integration tests import the same file through the admin API (`tools/keycloak_local.py`, `backend/tests/core/http/keycloak_support.py`). A realm imported before `horizon-provisioner` or `horizon-admin` existed lacks it: delete the local realm and restart Keycloak, or run `make reset`.

## The provisioner's secret

The realm import gives `horizon-provisioner` a random secret that nothing reads. Per environment, a human with realm-admin rights:

1. Regenerates the client's secret (admin console: Clients → `horizon-provisioner` → Credentials → Regenerate; or `kcadm.sh create clients/<id>/client-secret -r horizon`).
2. Stores it in the environment's secret store as `HORIZON_KEYCLOAK_PROVISIONER_SECRET`, mounted only into the operator job that runs `horizon.entrypoints.admin`. The api and worker processes refuse to start with it outside the local environments.

To rotate it, regenerate the secret and update the stored value: the old one stops working at once, and only the next operator job needs the new one. Locally `make up` sets a synthetic value (`tools/keycloak_local.py`).
