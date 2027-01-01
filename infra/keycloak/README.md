# Keycloak realm

`horizon-realm.json` is the realm `horizon`, the same on every environment ([ADR-0011](../../docs/02-adr/0011-keycloak-identity.md), [08 §2](../../docs/01-architecture/08-multi-tenancy-and-security.md#2-identity)). It holds no organizations, secrets or users other than the provisioning client's service account.

| Part | Setting |
|---|---|
| Organizations | On: one per tenant, with the tenant id in the attribute `tenant_id` ([#192](https://github.com/VoryxalSoftworks/project-horizon/issues/192) creates them) |
| `horizon-web` | Public client: Authorization Code + PKCE S256 only; no password grant, implicit flow or service account. Emits the audience `horizon-api` and the claim `tenant_organizations`: the organization of the request's `organization` scope with its attributes (`organization:<alias>` names one, `organization` the one chosen, `organization:*` all of them, which the API refuses for a user of several). Name and e-mail only on request (optional scopes): `GET /v1/me` answers the name when the sign-in asked for `profile`. A federated sign-in adds the claim `idp`, the alias of the tenant's identity provider |
| `horizon-api` | Bearer-only: the audience of access tokens, and the client roles of 08 §3. Its internal `id` is fixed: `horizon-provisioner` and `horizon-members` cannot look it up, and both need it to read or map roles (`ROLES_CLIENT_ID` of the tenancy module's adapter) |
| `horizon-provisioner` | Confidential client of tenant provisioning, client credentials only: its service account holds only `manage-organizations`, `view-organizations`, `query-users` (which opens the list endpoints and shows no user by itself) and `view-identity-providers` (for `tenant-erase`: a realm imported before it needs the role assigned, or the command refuses) of `realm-management`; its reach over users is in "Fine-grained admin permissions" below. Used by the operator commands `create-tenant`, `deactivate-user`, `remove-member`, `members-sync` and `reset-second-factor`, and by the [provisioner](../../docs/04-operations/provisioner.md), never by api or worker pods. The secret is set per environment as `HORIZON_KEYCLOAK_PROVISIONER_SECRET` |
| `horizon-members` | Confidential client of the identity worker ([ADR-0023](../../docs/02-adr/0023-identity-worker.md)), client credentials only, with `manage-organizations`, `view-organizations`, `manage-users` and `manage-identity-providers` of `realm-management`: it invites, changes and removes the members of tenants, reads them daily to correct our list, and connects tenants' own identity providers. Only that worker and the operator job of `set-member-roles` hold it. The secret is set per environment as `HORIZON_KEYCLOAK_MEMBERS_SECRET` |
| `horizon-users` | Group that every new user joins (a default group), with a fixed `id`. It holds no roles: the permissions below are given over its members |
| `admin-permissions` | Keycloak's own client for fine-grained admin permissions, declared here with the realm's permissions |
| Tokens | RS256; access 270 s, so with the API's 30 s of clock skew a revoked user's access ends within 5 minutes; refresh tokens rotate and can be used once. Ending a user's sessions revokes their refresh tokens |
| Login | Browser flow `horizon browser`: password, then the second factor of every local account (`horizon second factor`): its WebAuthn key if it has one, else OTP, which a user without either sets up on that sign-in (`CONFIGURE_TOTP`) before any token. A federated user signs in at the tenant's identity provider and Keycloak asks nothing more. Their first sign-in (`horizon first broker login`) asks them nothing and makes a new account, a member of the organization when their e-mail is in its domain; an e-mail that a local account already has is refused, not linked, since that account's second factor would be skipped from then on (linking one is an admin's act); brute-force protection on. Within the SSO session, a request with an `organization` scope goes through Keycloak's organization step instead of the password: a user of several organizations picks one on Keycloak's selection page, or `organization:<alias>` names it. The step runs only once a user is set, which at that point only the session cookie does; the realm checks it with the role `default-roles-horizon`, which every user holds. A user without that role gets no organization step: the password form, and with the plain `organization` scope no choice, so a token the API refuses (fail closed). No one sees a user's organizations before their password, and a forced re-authentication (`prompt=login`, an expired `max_age`) still goes through the password and OTP. A changed realm needs the local realm deleted and imported again |
| Mail | `smtpServer` holds `${HORIZON_SMTP_*:default}` placeholders: the import resolves them from the Keycloak container's environment (`HOST`, `PORT`, `FROM`, `AUTH`, `USER`, `PASSWORD`, `STARTTLS`, `SSL`), and the defaults are the local stack's Mailpit. `verifyEmail` on: a local account with an unverified address gets a verification mail at sign-in and no token before. `resetPasswordAllowed` on, with the flow `horizon reset credentials`: the mailed link, then the second factor the user already has (`horizon reset second factor`, a copy, since Keycloak runs a flow from one place only), then the new password. An account with no second factor (not yet enrolled, or federated) is refused there, so a mailbox alone neither sets a password nor enrols an OTP: an operator resets such an account |
| Languages | `pt-BR` (default) and `en`, for the pages and the mail. `localizationTexts` holds the invitation's mail in both: `executeActionsSubject`, `executeActionsBody` and `executeActionsBodyHtml`, with `{0}` the link and `{4}` how long it lasts. Nothing else sends that mail. A text that needs an apostrophe doubles it (`''`) |
| Events | Login and admin events kept 30 days |

Each environment sets `HORIZON_SMTP_*` on its Keycloak before the realm is imported; left unset, the realm sends to `mailpit:1025`, which only the local stack has, so verification and reset mail is lost and a user with an unverified address cannot sign in. An environment whose realm was imported before this file changed keeps its old flows and settings: delete and import the realm again, or apply the flows, `smtpServer`, `verifyEmail` and `resetPasswordAllowed` through the admin API, then check that a local account is asked for a second factor; `HORIZON_SMTP_PASSWORD` comes from the secret store. A realm already imported keeps the settings it was imported with: change them in the admin console (Realm settings → Email).

Redirect URIs are the local web app's; each environment adds its own when it is provisioned ([#90](https://github.com/VoryxalSoftworks/project-horizon/issues/90)).

Locally, Compose imports the file on start when the realm is missing (`--import-realm`), and `make up` sets the synthetic local secrets of the two confidential clients (`tools/keycloak_local.py`). CI starts Keycloak before the checkout, so the integration tests import the same file through the admin API (`tools/keycloak_local.py`, `backend/tests/core/http/keycloak_support.py`). `make up` refuses a local realm imported before the fine-grained admin permissions: delete the realm `horizon` in the admin console and run `make up` again, or run `make reset`, which also wipes the other volumes.

## Fine-grained admin permissions

`horizon-provisioner` has no `manage-users`: that role reaches every user and bypasses these permissions ([Keycloak's documentation](https://www.keycloak.org/docs/latest/server_admin/#_fine_grained_permissions)). The realm file gives instead:

| Permission | On | To |
|---|---|---|
| `view-members`, `manage-members` | The group `horizon-users` | The provisioner's service account |
| `view` | The client `horizon-api` | The provisioner's service account. Without it Keycloak answers a member's roles as an empty list, not as an error, and the last tenant admin would lose their protection |
| `reset-password` | All users | Nobody. Without it, whoever manages a user may also reset their password |

- **It can** disable a user, end their sessions, read and remove memberships, delete second factors (`reset-second-factor`), and read, correct and delete an account (`user-export`, `user-correct`, `user-delete`).
- **It cannot** create a user, set or delete a password, map a role, impersonate, or change a service account.
- **Keycloak cannot separate** disabling a user from deleting them, changing their e-mail and profile, linking them to an existing identity provider, or adding an OTP or WebAuthn credential. These can take an account over, so the secret stays in the operator job.
- **`manage-organizations` remains.** It lets the client have Keycloak mail an organization's invitation; the recipient registers an account, which holds no role.

The permissions' decision strategy is `AFFIRMATIVE`: with Keycloak's default, `UNANIMOUS`, the denial of `reset-password` also denies managing the user. Only the realm import can set it: the admin API refuses. With `AFFIRMATIVE` a grant wins over a denial, so a permission added later cannot take away what another gives.

A realm imported before these permissions is deleted and imported again. A user outside `horizon-users` (brought in by a partial import, or taken out of the group) is out of the provisioner's reach: its commands, `deactivate-user` included, are refused for them until a realm admin adds them to the group.

## The user name is the e-mail

`registrationEmailAsUsername` keeps every account's user name equal to its e-mail, whoever makes or changes it, and everyone signs in with their e-mail. Without it, `user-correct` would leave the old address as the user name of an invited account (ADR-0027), so a realm without it refuses the command.

A realm imported before this setting gets it without a new import: a realm admin turns on **Realm settings → Login → Email as username**, or runs `kcadm.sh update realms/horizon -s registrationEmailAsUsername=true`. Locally `make up` does it. An account whose user name is something else keeps it until the account is next edited.

## Customer SSO

The connections to tenants' own identity providers ([#37](https://github.com/VoryxalSoftworks/project-horizon/issues/37), [ADR-0032](../../docs/02-adr/0032-sign-in-through-a-tenants-own-provider.md)) are not in the realm file: the identity worker makes them. A realm imported before needs three changes, which `make up` makes locally and a realm admin makes elsewhere:

1. Clients → `horizon-members`: under **Service account roles**, and under **Client scopes → dedicated scope → Scope**, add the role `manage-identity-providers` of `realm-management`. Without it the worker's changes fail (`change_not_made`).
2. Authentication → `horizon first broker login` → **Review Profile** → settings: **Update profile on first login** to `off`. Without it, a SAML provider that sends no name lets the person type any address.
3. Realm settings → User profile → `username` and `email`: only **admin** can edit. Without it, one that sends no address does the same.

## The provisioner's secret

The realm import gives `horizon-provisioner` a random secret that nothing reads. Per environment, a human with realm-admin rights:

1. Regenerates the client's secret (admin console: Clients → `horizon-provisioner` → Credentials → Regenerate; or `kcadm.sh create clients/<id>/client-secret -r horizon`).
2. Stores it in the environment's secret store as `HORIZON_KEYCLOAK_PROVISIONER_SECRET`, mounted only into the operator job that runs `horizon.entrypoints.admin` and into the provisioner. Every other process refuses to start with it outside the local environments.

To rotate it, regenerate the secret and update the stored value: the old one stops working at once. The next operator job needs the new one, and the provisioner a restart. Locally `make up` sets a synthetic value (`tools/keycloak_local.py`).

## The members client's secret

`horizon-members` gets its secret as the provisioner does: a human regenerates it and stores it as `HORIZON_KEYCLOAK_MEMBERS_SECRET`, mounted only into the worker of the queue `horizon-identity` and into the operator job when it runs `set-member-roles`. That worker also needs the database role `identity_rt` and `HORIZON_WEB_URL`, the web app's address, which must be a redirect URI of `horizon-web`. To rotate the secret, stop the worker, regenerate the secret, update the stored value and start the worker again: changes asked for while no worker runs wait up to 30 minutes. A worker that still has the old secret fails each change at once (`change_not_made`).

The operator's `deactivate-user`, `remove-member`, `set-member-roles` and `members-sync` keep the tenant's list of members, so their job runs with the database role `identity_rt`. The worker compares each tenant's list with the realm every day; `members-sync --tenant <id>` does it at once ([runbook](../../docs/04-operations/members-sync.md)).

## A lost second factor

There are no recovery codes. A local account that lost its OTP device or WebAuthn key is reset by an operator:

1. Confirm who is asking by a channel other than the account: a tenant admin of the user's tenant vouches for them, or the request comes from the e-mail address on the account and is confirmed by a call. A request through the account itself proves nothing.
2. Find the user's id (`sub`): admin console → Users, or ask the tenant admin.
3. Run `python -m horizon.entrypoints.admin reset-second-factor --user <id>` in the operator job. It deletes the user's OTP, WebAuthn and recovery-code credentials, keeps the password, ends every session and records `user.second_factor_reset` with the number of credentials deleted in each tenant the user belongs to. Keycloak's admin events also keep the deletions.
4. The user signs in with their password and sets up OTP before any token.

The command is safe to run again after a failure: a retry deletes what is left and records the events again, with only what it deleted in `credentials`. It prints the tenants it audited; a user of no tenant is reset with no audit event (Keycloak's admin events still keep it).

A federated user is refused (`federated_user`): their second factor is their identity provider's. A local account that an admin linked to an identity provider is refused too: remove the link first.

## The platform admins' realm

`horizon-platform-realm.json` is the realm `horizon-platform`: the accounts of the Horizon team for the internal admin console ([ADR-0031](../../docs/02-adr/0031-platform-admins-and-the-admin-console.md)). It is apart from the customers' realm because two service accounts there can change any user. It holds no users and no secrets.

| Part | Setting |
|---|---|
| Sign-in | Flow `platform browser`: password, then a security key or passkey with user verification, for everyone. An account without a key registers one on that sign-in, before any token |
| Other ways in | None: no OTP, identity provider, self-registration, reset by e-mail or service account. The realm's password grant always refuses, for Keycloak's built-in `admin-cli` too |
| `horizon-console` | Bearer-only: the audience of the tokens, with the one role `platform-admin` |
| `horizon-console-web` | Public client, Authorization Code + PKCE S256. The console refuses a token of any other client |
| Tokens and sessions | As the customers' realm: 270 s, 30 minutes idle, 10 hours at most |

**Its address has a host name.** Browsers accept a security key only on a page with one, never on an IP address. Deployed, Keycloak has a name anyway. The local stack's Keycloak is at `http://127.0.0.1:8080`, so `tools/keycloak_local.py` (`make up`) gives this realm alone the address `http://localhost:8080` (its `frontendUrl`), which its tokens then name as their issuer.

**Where it sends people back to.** Port 5174 of their own computer, and nowhere else. Deployed, that is a port-forward to the console's pod ([runbook](../../docs/04-operations/admin-console.md#3-reach-it)).

**A new platform admin.** A Keycloak administrator creates the user in this realm with a temporary password, maps the role `platform-admin` of `horizon-console`, and hands the password over in person or by a call. Until the first sign-in the password alone registers a key, so it is done at once, and the administrator checks then that the account has the person's key (Users → Credentials).

**One who leaves, or whose key or session may be stolen.** Disable the user and sign out their sessions: their access ends within 5 minutes. Their changes are in the log of each tenant, as `platform_admin` with their user id. The event names what a change of plan replaced.

**A lost key.** Confirm who is asking by a call, delete the credential, set a new temporary password, and go on as for a new one.

## The suppliers' realm

`horizon-suppliers-realm.json` is the realm `horizon-suppliers`: the accounts of the people who read forecasts for a customer's supplier ([ADR-0036](../../docs/02-adr/0036-let-suppliers-in-through-a-door-of-their-own.md)). They are nobody's members, so they are apart from the customers' realm. Which customers a person reads for is in the database, not here.

| Part | Setting |
|---|---|
| Sign-in | A password and a second factor (OTP or security key), as a local account of the customers' realm |
| Other ways in | None: no self-registration, identity provider or password grant. An account is made only by an invitation |
| `horizon-portal` | Bearer-only: the audience of the tokens. It has no role |
| `horizon-portal-web` | Public client, Authorization Code + PKCE S256. The portal refuses a token of any other client |
| `horizon-supplier-accounts` | Confidential client, client credentials only, with `manage-users` of this realm: the identity worker makes, mails and deletes accounts with it. Its secret is `HORIZON_KEYCLOAK_SUPPLIER_ACCOUNTS_SECRET`, made as that of `horizon-members` and mounted only into that worker and the operator jobs that erase a tenant or answer a data subject |
| Tokens and sessions | As the customers' realm: 270 s, 30 minutes idle, 10 hours at most |
| Languages of its pages | pt-BR, en and es, by the browser's language |

**Where it sends people back to.** Port 5175 of this computer, where [`apps/portal`](../../apps/portal/README.md) runs, and nowhere else. No deployed environment has this realm yet.
