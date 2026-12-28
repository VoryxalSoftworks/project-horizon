# Customer SSO

How a customer's own identity provider is connected, what to look at when a sign-in fails, and how to try a real provider. The rules are in [security §2.1](../01-architecture/08-multi-tenancy-and-security.md#21-sign-in-through-a-tenants-own-provider), the reasons in [ADR-0032](../02-adr/0032-sign-in-through-a-tenants-own-provider.md).

## Before the first connection of an environment

A realm imported before [#37](https://github.com/VoryxalSoftworks/project-horizon/issues/37) needs three changes by a realm admin ([infra/keycloak](../../infra/keycloak/README.md#customer-sso)). The migration goes first, then the identity worker, then the API: an API ahead of its worker asks for changes that nobody makes (`change_lost` after an hour).

## Connect a provider

A tenant admin does it at `/admin/sso` of the web app, in the order of the page: domains, what to register, the connection. It needs `sso.manage`. Through the API the steps are these. Each change answers `202`: read `GET /v1/sso` until nothing is `checking` or `running`.

1. `POST /v1/sso/domains` with the domain of the e-mail addresses. Publish the TXT record of the answer (`record_name`, `record_value`), then `POST /v1/sso/domains/{id}:verify`.
2. Register Horizon at the provider with the `redirect_uri` (and, for SAML, the `entity_id`) of `GET /v1/sso`.
3. `PUT /v1/sso/connection` with the `ETag` of `GET /v1/sso` in `If-Match`.
4. People sign in at `sign_in_path` (`/sso/<slug>`). The first sign-in makes the account; no invitation is needed.

| Provider | What to register | What to send |
|---|---|---|
| Entra ID (`entra`) | An app registration of the type web, for this directory only. Add the optional claims `email` and `groups` to the ID token, the groups as ids and limited to those assigned to the application: above 200 groups Entra ID sends none, and everybody would lose their roles | `directory_id`, `client_id`, `client_secret`, `client_secret_ends_on` |
| Google (`google`) | An OAuth client of the type web, with the user type internal | `client_id`, `client_secret`. Google sends no groups over OIDC: leave `groups` empty and give roles in Horizon, or use SAML |
| Okta (`okta`) | An OIDC web application, with a groups claim | `host`, `client_id`, `client_secret` |
| Any other, or Google with groups (`saml`) | A SAML application with a signed assertion and a persistent name id that never changes for a person | `entity_id`, `sign_in_url`, `certificates`, and the names of the attributes when they are not `email`, `groups`, `firstName` and `lastName` |

## When something fails

| `error_code` or symptom | Reason | What to do |
|---|---|---|
| `sso_domain_not_proven` | The TXT record was not found | Check the name and the value, wait for the DNS, verify again |
| `sso_domain_taken` | Another tenant proved it | Find out which company owns the domain. A realm admin sees it in the organizations |
| `sso_needs_local_admin` | No tenant admin has a Horizon account | Invite one, by an address outside the provider's domains if need be |
| `sso_provider_fixed` | People signed in through another provider, application or protocol | Those accounts belong to the old one. It takes an operator: delete them with `user-delete`, then ask again |
| A domain stays `removing` | The change stopped half way | Ask for the removal again. Its people are signed out and disabled once it is done |
| Everybody of a domain is disabled | The domain was removed | After it is proven again, a realm admin enables the accounts |
| Keycloak shows a form without a way on | SAML, and no attribute with the address came | Correct the name of the attribute (`email_attribute`) or the provider |
| `change_not_made`, `change_lost` | Keycloak did not answer, or refused the worker | Look at the logs of `horizon-worker-identity`, then ask again |
| Keycloak says that the token does not match the essential claim | The provider sent no address, or one outside the proven domains; for Google, no `hd` | Prove the domain, or add the `email` claim |
| The person signs in and has no organization | SAML, with an address outside the domains | Prove the domain. The account goes with the next daily comparison |
| The person has no role | No group of theirs is in the pairs | Correct the groups or the pairs, then sign in again |
| An address that had a Horizon account is refused | Accounts are never linked by address | They go on signing in with their password |

**The provider is down:** a tenant admin with a Horizon account signs in at `/sso` of the web app (without the slug), with password and second factor. That address always leads to the password form. **A certificate or a secret ends:** `GET /v1/sso` marks it 30 days before, and the tenant's admins get a notice in the app and by mail 30 and 7 days before. Nobody is told while the connection is off, or of a client secret whose last day was not given. Send the new certificate next to the old one, and leave the old one out once the provider signs with the new.

**Somebody must lose access now:** `deactivate-user`. Removing them at the provider only stops the next sign-in, and a session lasts up to 10 hours. With [provisioning over SCIM](customer-provisioning.md) the provider ends it too, at its next sync.

## Try a real provider

The tests sign in with a second Keycloak realm that answers in the shape of Entra ID and Google. They prove this side only. A person who owns a test directory does the rest, with synthetic people:

1. Connect it as above, in an environment that the internet reaches: the provider sends the browser back there.
2. Sign in with a person of a mapped group, and see the role in `GET /v1/me`. Move them to another group and sign in again. Take every group away and sign in again.
3. Try an address of a domain that is not proven, and for Google a consumer account. Both must be refused, and leave no account.
4. Do it for Entra ID over OIDC and SAML, and for Google over OIDC and SAML.
5. Record in the issue: the provider, the protocol, the date, the claims that came (their names only), and each result. No secret, and no address of a real person.
