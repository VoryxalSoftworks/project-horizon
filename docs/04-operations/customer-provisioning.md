# Customer provisioning (SCIM)

How a customer's directory is connected so that whoever leaves the company loses access to Horizon, what to look at when somebody still has it, and how to try a real directory. The rules are in [security §2.2](../01-architecture/08-multi-tenancy-and-security.md#22-provisioning-by-a-tenants-own-directory-scim), the reasons in [ADR-0033](../02-adr/0033-provision-people-over-scim.md).

## Connect a directory

A tenant admin does it on the company sign-in screen (`/admin/sso`), in the card "Company directory".

1. Prove the company's domain and connect its provider: [Customer SSO](customer-sso.md). Only people at a proven domain are provisioned.
2. Make the key. It is shown once, and lasts at most 12 months. Through the API: `POST /v1/api-keys` with `{"name": "directory", "permissions": ["scim.provision"]}`.
3. At the provider, set the address that the card shows (`https://<app>/api/v1/scim/v2`) and the key as the bearer token. The card then shows the first call, up to two minutes later.
4. **Leave groups off.** Horizon answers `501` to them for now. Roles come from the groups of the sign-in, or from Horizon.
5. **Let the provider admit only assigned people**, so that nobody it calls inactive can sign in for the first time.

| Provider | Setting |
|---|---|
| Entra ID | An enterprise application of its own, not from the gallery. Map `externalId` to `objectId`, and not to `mailNickname`, which a new employee can get again. "Tenant URL" is the address, "Secret Token" the key. Turn off "Provision Microsoft Entra ID Groups". Keep `userName` as the matching attribute, or `externalId`. Under Properties, "Assignment required?" is Yes. The flag `aadOptscim062020` is not needed: its requests and the default ones are both read |
| Okta | An application with SCIM 2.0 and "HTTP Header" authentication. The unique field is `userName`. Turn on "Create Users", "Update User Attributes" and "Deactivate Users". Leave "Push Groups" and "Import Groups" off |

**The address must be the one of the sign-in.** Horizon finds the account by the work address that SCIM sends, then by the `userName`. One of the two must equal the `email` that the provider sends at a sign-in.

**Change the key:** "Replace the key" makes a second one, and the first goes on working. Set the new one at the provider, wait until the card shows a call with it, then revoke the first. Two work at a time. When a key ends, the provider's requests get `401` and nobody is shut out any more. Tenant admins are told 30 and 7 days before, in the app and by mail, until the directory uses a newer key. Nobody is told in advance of a key made to last 7 days or less.

## Somebody left

| What | When it ends |
|---|---|
| Sign-ins, sessions and refresh tokens | About 30 seconds after the directory's request |
| An access token already issued | At most 5 minutes later |

Entra ID sends its changes about every 40 minutes. When it cannot wait, or the account was taken over: `deactivate-user`. SCIM does not undo it.

API keys that the person made go on: they are the tenant's. A tenant admin sees who made each one.

## When something is wrong

| Symptom | Reason | What to do |
|---|---|---|
| `400`, the address is not in a domain that the company proved | A guest, or another domain | Prove the domain, or leave the person out of the assignment |
| `409` on creating | Another user has the `userName` or the address | Look for them with a filter. Two people never share an address |
| `401` | The key ended or was revoked | Make another |
| On the card, among those who still have access | The card says why: the last tenant admin, a member of another organization too, or a change that is not made yet | The rows below. One that stays "being shut out" for more than some minutes: the worker or the scheduler, as when nobody is shut out |
| Inactive at the provider, not on that list, and still in | The audit log has no `member.deactivated`: the address differs from the sign-in's, or the account is not the tenant's | Compare the address with the members page. `deactivate-user` meanwhile |
| Reads as `active: true` after being shut out | `member.deactivation_refused` in the audit log: the tenant's last admin with a Horizon account | Make somebody else one. The daily run does the rest, at most a day later |
| `member.deactivation_refused` with `managed_member` | The person belongs to another tenant too and came through the provider | They are signed out, and the provider no longer admits them. An operator removes the membership that is wrong |
| A new employee cannot sign in, and their address was somebody's | The earlier account still has the address. SCIM never gives it to another person | `user-delete` of the earlier account, once the customer confirms it |
| `503` now and then | The person's last change is being made | Nothing: the directory asks again |
| Active again at the provider, and still out | An operator deactivated the account, or its domain was removed | A realm admin enables it, once it is known why |
| Nobody is shut out | The worker or the scheduler | `SELECT * FROM core.due_work WHERE kind = 'scim-apply'`, then the log of `horizon-worker-identity` and [the scheduler](scheduler.md) |
| A person deleted with `user-delete` is back on the directory's list | The directory still has them assigned, and sends them again | The customer removes them at the directory first |

**The address changed at the provider.** SCIM keeps the new one and still finds the account. The account keeps its old address, as ADR-0032 says: only a realm admin changes that of somebody who comes through a provider.

## Try a real directory

The tests send the requests that Entra ID and Okta document (`test_scim_providers.py`). They prove this side only. A person who owns a test directory does the rest ([`p2-scim-real-providers`](../../.github/roadmap/backlog/phase-2.toml)), with synthetic people, in an environment that the internet reaches:

1. Connect it as above. "Test connection" (Entra ID) or "Test API Credentials" (Okta) succeeds.
2. Assign a person, wait for the sync, sign in as them.
3. Unassign them: the session ends, and they cannot sign in. Assign them again: they can.
4. Change their name and their address. Delete them at the directory.
5. Revoke the key, and see how the provider says so. Replace it.
6. Record in the issue: the provider, the date, the requests that came (attribute names only) and each result. No key, and no address of a real person.
