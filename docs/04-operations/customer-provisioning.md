# Customer provisioning (SCIM)

How a customer's directory is connected so that whoever leaves the company loses access to Horizon, and whoever leaves a group loses its role, what to look at when somebody still has it, and how to try a real directory. The rules are in [security §2.2](../01-architecture/08-multi-tenancy-and-security.md#22-provisioning-by-a-tenants-own-directory-scim), the reasons in [ADR-0033](../02-adr/0033-provision-people-over-scim.md) and, for groups, [ADR-0035](../02-adr/0035-take-roles-away-by-scim-groups.md).

## Connect a directory

A tenant admin does it on the company sign-in screen (`/admin/sso`), in the card "Company directory".

1. Prove the company's domain and connect its provider: [Customer SSO](customer-sso.md). Only people at a proven domain are provisioned.
2. Make the key. It is shown once, and lasts at most 12 months. Through the API: `POST /v1/api-keys` with `{"name": "directory", "permissions": ["scim.provision"]}`.
3. At the provider, set the address that the card shows (`https://<app>/api/v1/scim/v2`) and the key as the bearer token. The card then shows the first call, up to two minutes later.
4. **Groups are optional.** Without them, a change of somebody's groups reaches their role at the next sign-in. With them, about 30 seconds after the directory says so ([Groups](#groups)). Turn them on after the users.
5. **Let the provider admit only assigned people**, so that nobody it calls inactive can sign in for the first time.

| Provider | Setting |
|---|---|
| Entra ID | An enterprise application of its own, not from the gallery. Map `externalId` to `objectId`, and not to `mailNickname`, which a new employee can get again. "Tenant URL" is the address, "Secret Token" the key. For groups, keep `externalId` mapped to `objectId` there too, and assign the groups of the pairs to the application; without them, turn off "Provision Microsoft Entra ID Groups". Keep `userName` as the matching attribute, or `externalId`. Under Properties, "Assignment required?" is Yes. The flag `aadOptscim062020` is not needed: its requests and the default ones are both read |
| Okta | An application with SCIM 2.0 and "HTTP Header" authentication. The unique field is `userName`. Turn on "Create Users", "Update User Attributes" and "Deactivate Users". Leave "Import Groups" off. For groups, push the ones of the pairs under "Push Groups", and assign people through another group: Okta does not support one group for both |

**The address must be the one of the sign-in.** Horizon finds the account by the work address that SCIM sends, then by the `userName`. One of the two must equal the `email` that the provider sends at a sign-in.

**Change the key:** "Replace the key" makes a second one, and the first goes on working. Set the new one at the provider, wait until the card shows a call with it, then revoke the first. Two work at a time. When a key ends, the provider's requests get `401` and nobody is shut out any more. Tenant admins are told 30 and 7 days before, in the app and by mail, until the directory uses a newer key. Nobody is told in advance of a key made to last 7 days or less.

## Groups

Roles come from the pairs of group and role of the SSO connection, at a sign-in. SCIM gives nobody a role. It takes one away sooner, from people who come through the company's provider:

| At the directory | In Horizon, in about 30 seconds |
|---|---|
| Somebody left every group of a role | The role goes, and they are signed out |
| The same, and a pair of the role names a group that the directory does not send | They are signed out. The role stays until they sign in, and then the provider decides |
| Somebody joined a group of a role they do not have | They are signed out. The next sign-in gives the role |
| A group was deleted, is no longer pushed, or was renamed (when the pair has its name) | As if everybody had left it |

- **Send every group of the pairs,** and people in them directly: a group inside a group is not followed.
- **A pair has the group's object id with Entra ID, and its name with Okta,** as in the sign-in. A group that is sent with an `externalId` is never found by its name.
- **Before renaming or deleting a large group,** warn its people: they are all signed out once. Whoever still has the group at the provider gets the role back at the sign-in.
- Members with a Horizon password keep their roles, whatever their groups are.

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
| `400`, a member to add is not a user provisioned here | The person is not assigned to the application, or was deleted here | Assign them, then let the directory send the group again. Nothing of that request was made |
| `400` with `tooMany` | More than 1,000 groups, 10,000 members in one, or 200,000 in all | Send only the groups of the pairs |
| Left the group, and still has the role | `member.signed_out` with `group_left` in the audit log: a pair of the role names a group that was never sent. No event: the pair has another id or name than the group, or the group was sent without the person | Send every group of the pairs. Compare the pair with the group's `externalId`, or its name. The next sign-in puts the role right |
| Left the group, and the role stayed, for everybody: they were signed out, or there is not even an event | The last change of the SSO connection was not made (`GET /v1/sso` says `failed`), so nobody knows which pairs decide | Save the connection again, until it is made |
| Signed out, and the role came back | The provider still sends the group at the sign-in: through a nested group, or its change is not through yet | Correct the groups at the provider |
| `503` now and then | The person's last change is being made, or another request changes the groups or adds a user: those run one after the other | Nothing: the directory asks again |
| Active again at the provider, and still out | An operator deactivated the account, or its domain was removed | A realm admin enables it, once it is known why |
| Nobody is shut out, or no role goes | The worker or the scheduler, or a change of the connection that is still being made | `SELECT * FROM core.due_work WHERE kind = 'scim-apply'`, then the log of `horizon-worker-identity` and [the scheduler](scheduler.md) |
| A person deleted with `user-delete` is back on the directory's list | The directory still has them assigned, and sends them again | The customer removes them at the directory first |

**The address changed at the provider.** SCIM keeps the new one and still finds the account. The account keeps its old address, as ADR-0032 says: only a realm admin changes that of somebody who comes through a provider.

## Try a real directory

The tests send the requests that Entra ID and Okta document (`test_scim_providers.py`). They prove this side only. A person who owns a test directory does the rest ([`p2-scim-real-providers`](../../.github/roadmap/backlog/phase-2.toml)), with synthetic people, in an environment that the internet reaches:

1. Connect it as above. "Test connection" (Entra ID) or "Test API Credentials" (Okta) succeeds.
2. Assign a person, wait for the sync, sign in as them.
3. Unassign them: the session ends, and they cannot sign in. Assign them again: they can.
4. Change their name and their address. Delete them at the directory.
5. Revoke the key, and see how the provider says so. Replace it.
6. Send a group of a pair: assign somebody who signed in, take them out of it, and see the role and the session go. Put them back, sign in, and see the role. Rename the group, then delete it.
7. Record in the issue: the provider, the date, the requests that came (attribute names only) and each result. No key, and no address of a real person.
