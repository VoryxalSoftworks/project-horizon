# Keycloak realm

`horizon-realm.json` is the realm `horizon`, the same on every environment ([ADR-0011](../../docs/02-adr/0011-keycloak-identity.md), [08 §2](../../docs/01-architecture/08-multi-tenancy-and-security.md#2-identity)). It holds no organizations, secrets or users other than the provisioning client's service account.

| Part | Setting |
|---|---|
| Organizations | On: one per tenant, with the tenant id in the attribute `tenant_id` ([#192](https://github.com/VoryxalSoftworks/project-horizon/issues/192) creates them) |
| `horizon-web` | Public client: Authorization Code + PKCE S256 only; no password grant, implicit flow or service account. Emits the audience `horizon-api` and the claim `tenant_organizations`: the organization of the request's `organization` scope with its attributes (`organization:<alias>` names one, `organization` the one chosen, `organization:*` all of them, which the API refuses for a user of several). Name and e-mail only on request (optional scopes): `GET /v1/me` answers the name when the sign-in asked for `profile`. A federated sign-in adds the claim `idp`, the alias of the tenant's identity provider |
| `horizon-api` | Bearer-only: the audience of access tokens, and the client roles of 08 §3. Its internal `id` is fixed: `horizon-provisioner` cannot look it up, and `set-member-roles` needs it (`ROLES_CLIENT_ID` of the tenancy module's adapter) |
| `horizon-provisioner` | Confidential client of tenant provisioning, client credentials only: its service account holds only `manage-organizations`, `view-organizations` and `manage-users` of `realm-management` (`manage-users` reaches every user: it can disable them, end their sessions, create them, reset their credentials and map `horizon-api` roles, but not grant the realm's admin roles or impersonate). Used by the operator commands `create-tenant`, `deactivate-user`, `remove-member`, `set-member-roles` and `reset-second-factor`, never by api or worker pods. The secret is set per environment as `HORIZON_KEYCLOAK_PROVISIONER_SECRET` |
| `horizon-members` | Confidential client of the identity worker ([ADR-0023](../../docs/02-adr/0023-identity-worker.md)), client credentials only, with the provisioner's three `realm-management` roles: it invites, changes and removes the members of tenants. Only that worker holds it. The secret is set per environment as `HORIZON_KEYCLOAK_MEMBERS_SECRET` |
| Tokens | RS256; access 270 s, so with the API's 30 s of clock skew a revoked user's access ends within 5 minutes; refresh tokens rotate and can be used once. Ending a user's sessions revokes their refresh tokens |
| Login | Browser flow `horizon browser`: password, then the second factor of every local account (`horizon second factor`): its WebAuthn key if it has one, else OTP, which a user without either sets up on that sign-in (`CONFIGURE_TOTP`) before any token. A federated user signs in at the tenant's identity provider and Keycloak asks nothing more. Their first sign-in (`horizon first broker login`) makes a new account, a member of the organization when their e-mail is in its domain; an e-mail that a local account already has is refused, not linked, since that account's second factor would be skipped from then on (linking one is an admin's act); brute-force protection on. Within the SSO session, a request with an `organization` scope goes through Keycloak's organization step instead of the password: a user of several organizations picks one on Keycloak's selection page, or `organization:<alias>` names it. The step runs only once a user is set, which at that point only the session cookie does; the realm checks it with the role `default-roles-horizon`, which every user holds. A user without that role gets no organization step: the password form, and with the plain `organization` scope no choice, so a token the API refuses (fail closed). No one sees a user's organizations before their password, and a forced re-authentication (`prompt=login`, an expired `max_age`) still goes through the password and OTP. A changed realm needs the local realm deleted and imported again |
| Mail | `smtpServer` holds `${HORIZON_SMTP_*:default}` placeholders: the import resolves them from the Keycloak container's environment (`HOST`, `PORT`, `FROM`, `AUTH`, `USER`, `PASSWORD`, `STARTTLS`, `SSL`), and the defaults are the local stack's Mailpit. `verifyEmail` on: a local account with an unverified address gets a verification mail at sign-in and no token before. `resetPasswordAllowed` on, with the flow `horizon reset credentials`: the mailed link, then the second factor the user already has (`horizon reset second factor`, a copy, since Keycloak runs a flow from one place only), then the new password. An account with no second factor (not yet enrolled, or federated) is refused there, so a mailbox alone neither sets a password nor enrols an OTP: an operator resets such an account |
| Languages | `pt-BR` (default) and `en`, for the pages and the mail. `localizationTexts` holds the invitation's mail in both: `executeActionsSubject`, `executeActionsBody` and `executeActionsBodyHtml`, with `{0}` the link and `{4}` how long it lasts. Nothing else sends that mail. A text that needs an apostrophe doubles it (`''`) |
| Events | Login and admin events kept 30 days |

Each environment sets `HORIZON_SMTP_*` on its Keycloak before the realm is imported; left unset, the realm sends to `mailpit:1025`, which only the local stack has, so verification and reset mail is lost and a user with an unverified address cannot sign in. An environment whose realm was imported before this file changed keeps its old flows and settings: delete and import the realm again, or apply the flows, `smtpServer`, `verifyEmail` and `resetPasswordAllowed` through the admin API, then check that a local account is asked for a second factor; `HORIZON_SMTP_PASSWORD` comes from the secret store. A realm already imported keeps the settings it was imported with: change them in the admin console (Realm settings → Email).

Redirect URIs are the local web app's; each environment adds its own when it is provisioned ([#90](https://github.com/VoryxalSoftworks/project-horizon/issues/90)).

Locally, Compose imports the file on start when the realm is missing (`--import-realm`), and `make up` sets the synthetic local secrets of the two confidential clients (`tools/keycloak_local.py`). It also adds `horizon-members`, the languages and the mail texts to a local realm imported before them. CI starts Keycloak before the checkout, so the integration tests import the same file through the admin API (`tools/keycloak_local.py`, `backend/tests/core/http/keycloak_support.py`). A realm imported before `horizon-provisioner` existed lacks it, and one imported before the fixed id of `horizon-api` refuses `set-member-roles`: delete the local realm and restart Keycloak, or run `make reset`.

## The provisioner's secret

The realm import gives `horizon-provisioner` a random secret that nothing reads. Per environment, a human with realm-admin rights:

1. Regenerates the client's secret (admin console: Clients → `horizon-provisioner` → Credentials → Regenerate; or `kcadm.sh create clients/<id>/client-secret -r horizon`).
2. Stores it in the environment's secret store as `HORIZON_KEYCLOAK_PROVISIONER_SECRET`, mounted only into the operator job that runs `horizon.entrypoints.admin`. The api and worker processes refuse to start with it outside the local environments.

To rotate it, regenerate the secret and update the stored value: the old one stops working at once, and only the next operator job needs the new one. Locally `make up` sets a synthetic value (`tools/keycloak_local.py`).

## The members client's secret

`horizon-members` gets its secret as the provisioner does: a human regenerates it and stores it as `HORIZON_KEYCLOAK_MEMBERS_SECRET`, mounted only into the worker of the queue `horizon-identity`. That worker also needs the database role `identity_rt` and `HORIZON_WEB_URL`, the web app's address, which must be a redirect URI of `horizon-web`. To rotate the secret, regenerate it, update the stored value and restart the worker; changes asked for meanwhile wait up to 30 minutes.

The operator's `deactivate-user`, `remove-member`, `set-member-roles` and `members-sync` keep the tenant's list of members, so their job runs with the database role `identity_rt`. `members-sync --tenant <id>` fills the list for a tenant whose members came another way: before user invitations, or through its identity provider.

## A lost second factor

There are no recovery codes. A local account that lost its OTP device or WebAuthn key is reset by an operator:

1. Confirm who is asking by a channel other than the account: a tenant admin of the user's tenant vouches for them, or the request comes from the e-mail address on the account and is confirmed by a call. A request through the account itself proves nothing.
2. Find the user's id (`sub`): admin console → Users, or ask the tenant admin.
3. Run `python -m horizon.entrypoints.admin reset-second-factor --user <id>` in the operator job. It deletes the user's OTP, WebAuthn and recovery-code credentials, keeps the password, ends every session and records `user.second_factor_reset` with the number of credentials deleted in each tenant the user belongs to. Keycloak's admin events also keep the deletions.
4. The user signs in with their password and sets up OTP before any token.

The command is safe to run again after a failure: a retry deletes what is left and records the events again, with only what it deleted in `credentials`. It prints the tenants it audited; a user of no tenant is reset with no audit event (Keycloak's admin events still keep it).

A federated user is refused (`federated_user`): their second factor is their identity provider's. A local account that an admin linked to an identity provider is refused too: remove the link first.
