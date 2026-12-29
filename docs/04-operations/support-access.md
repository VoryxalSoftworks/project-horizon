# Support access

How the Horizon team looks into a customer's problem with the customer's approval. The rules are in [security §2.2](../01-architecture/08-multi-tenancy-and-security.md#22-support-access), the reasons in [ADR-0034](../02-adr/0034-support-access-approved-by-the-tenant.md).

## Before you ask

Most questions need no access. A failed run has an `error_code`, which the customer sees and can tell you, and the worker's log names the run. Ask when that is not enough.

## Look into a problem

1. In the admin console, open the tenant and ask for support access. Write the reason for the customer, not for the team: what they reported, and what you want to look at. No name of a person and no number of theirs: the reason is kept as long as the tenant.
2. Ask for the shortest time that will do. It starts when they approve, not when you ask.
3. The customer's tenant admins get a notice and an e-mail. When it is urgent, call one of them: the request is at `/admin/support-access` of their app. After 72 hours without an answer it ends.
4. Look. Each list and each item you open is an entry in the customer's audit log, with your id. Open what you need.
5. End the access when you are done. Do not wait for the time to run out.

Do not copy what you saw into a ticket, a chat or an issue. Write what is wrong, with the ids of the run or the load.

## When something is refused

| Code | Reason | What to do |
|---|---|---|
| `support_access_wrong_state` | It was answered, ended or is over, or it still waits | Read the access again; ask for a new one if you still need it |
| `support_access_exists` | You have a request or an open access for this tenant | Use it, or end it first |
| `support_access_not_found` on a look | Somebody else asked for it | Ask for your own. An access belongs to one person |
| `support_reads_used` | 1,000 reads | End it and ask again. The customer sees both |
| `tenant_not_active` | The tenant is being closed | There is no support access to it |
| Lists that are empty although the customer has data | The database did not accept the read: the clocks of its server moved, or the console's code forgot the record | Try again. If it stays, stop: treat it as a bug of the console, never go around it |

## A customer whose admins cannot answer

Nobody at Horizon can approve instead. When the customer has no tenant admin who can sign in, confirm who is asking by another channel, then make the person the customer names a tenant admin with `set-member-roles`, as in [members sync](members-sync.md). That is in the customer's log too. They approve the access themselves.

## If you suspect misuse

- The customer, or you, can see every access and read in the tenant's audit log: the actions start with `support_access.`.
- A tenant admin ends an open access at `/admin/support-access`. To stop a platform admin everywhere, disable the account in the realm `horizon-platform`: their last token works for 5 minutes at most.
- An access that the customer did not approve is an incident ([runbook](incident-response.md)). Compare `answered_by` with the tenant's members and look for a recent `member.roles_changed`.

## Deploying it

The migration first, then the default workers, then the API and the scheduler, then the console. A default worker without the change marks the events delivered and tells nobody: the requests are still on the customer's screen.
