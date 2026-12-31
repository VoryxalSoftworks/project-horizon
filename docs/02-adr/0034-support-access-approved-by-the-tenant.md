# ADR-0034: Open a tenant's data to support only through an approval that the database checks

| | |
|---|---|
| **Status** | Accepted. Point 8 added in [#595](https://github.com/VoryxalSoftworks/project-horizon/issues/595). Points 5 and 7 amended and point 9 added in [#596](https://github.com/VoryxalSoftworks/project-horizon/issues/596), for the numbers in ClickHouse. Amends [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) and [ADR-0031](0031-platform-admins-and-the-admin-console.md) |
| **Date** | 2026-12-29 |
| **Deciders** | Recorded in [#551](https://github.com/VoryxalSoftworks/project-horizon/issues/551) |
| **Related** | [08 §2.3, §4, §10](../01-architecture/08-multi-tenancy-and-security.md#23-support-access) · [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) · [ADR-0021](0021-operator-tenant-context.md) · [ADR-0024](0024-api-keys-as-a-second-credential.md) · [ADR-0031](0031-platform-admins-and-the-admin-console.md) |

## Context

The Horizon team sometimes has to look at what a customer sees, to find why a forecast failed or data did not arrive. ADR-0031 keeps the admin console away from tenants' data and leaves to this decision how support reads it.

- **The console names the tenant itself.** Its tenant context comes from an id in a path, vouched for by the token of a platform admin. That is enough to change a plan. It is not enough to read a customer's data, because the one who asks would also be the one who vouches.
- **A check in the console's code protects against mistakes, not against whoever takes the console over.**
- **The read-only role of the API is too wide.** It exports, downloads and starts loads.
- **Some credentials cannot be limited by an approval.** Whoever can use the ClickHouse key can sign in as any tenant.

## Decision

1. **A tenant admin vouches.** An access is a row that the console's role may only ask for. Only the API's role may write the answer, and the API does so only for a verified user of that tenant with `support_access.manage`. The two sides have different realms, processes and database roles.
2. **The database checks it, at every statement.** Support reads views with named columns. A view shows only the rows of the tenant that the check names: one with an approved, unexpired and unended access, asked for by the same person. The context that the console makes is still needed, and opens nothing by itself.
3. **The record comes first.** A view answers only to a transaction that names a committed event of the tenant's log, seconds old, for that view. What cannot be recorded cannot be read.
4. **At most 4 hours from the approval, by the database's clock.** Any tenant admin and the person who asked can end it. The next statement is refused.
5. **Read-only means a list of views.** No change, nothing that starts work, no file, no secret and no personal data of members. The console holds no credential of ClickHouse. PostgreSQL hands it a login with each key, and the login alone reads no row.
6. **There is no other way in.** No emergency access, and no approval by the platform for a tenant without an admin.
7. **Data outside PostgreSQL opens only with a proof that PostgreSQL gives** (amended in [#596](https://github.com/VoryxalSoftworks/project-horizon/issues/596)). For the numbers in ClickHouse the proof is a key. `support.number_key` gives it out only while `support.reading` answers, so for a committed record, the person who asked, an approved and open access and a list that has the numbers. ClickHouse holds hashes of the keys, each for one tenant, one thing to look at and 5 seconds, with 5 more on each side for the clocks. Row policies on its tables show the rows of the tenant whose key was given and none otherwise, before any filter of the caller runs. When PostgreSQL or the worker that copies the hashes does not answer, nothing opens. The lake stays closed.
8. **An approval covers the list that its screen showed.** What support may see is a list with a version. The approval names the version that the tenant admin saw, the access keeps it, and the database compares it for each view. One that names none is for the first list. Whatever shows more is a new version, so nothing is added to an access that was approved before.
9. **An approval is for the whole tenant.** Support is not a member. A member's data scope neither limits nor widens it, and only somebody who sees the whole tenant can approve.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| The console checks the approval in its code | Little to build | Whoever takes the console over reads every tenant, and a forgotten check shows data | The database can check it at little cost |
| The API accepts platform admins with an approved access | Every screen of the customer at once | The process that faces the internet accepts a second realm; its database role reads every tenant whatever the approval; reads there start loads and exports | Undoes the separation of ADR-0031 |
| Support gets a temporary account in the tenant, as a viewer | No new code to read with | It looks like a user in lists and logs, can export, and needs a credential that makes members | Not visible as support, and wider than reading |
| A signed grant, as workflows have | Verified without a query | An end would need a list of revoked grants, so a query anyway. Who holds the key could sign one | A row that the platform cannot write says the same and ends at once |
| A separate support service with its own role | The console stays without any view | One more process, image, address and secret. The database asks for the same approval in both cases | Adds work to run and no protection |
| A restrictive policy on every business table | No views | Every table must be remembered, and a new column is shown by itself | A view shows only what was chosen |
| The tenant admin signs each approval with a security key | Not even the identity provider could forge it | Every tenant admin would need one, also those who sign in through their company | Too much for a tenant to get help. To be looked at again if a customer asks |
| Record the read in the transaction that reads | One transaction | A transaction that is rolled back after reading leaves no record | The record could be hidden |
| ClickHouse: a user for each access, made at the approval and dropped at its end | Nothing to copy | A process that may make users. When the drop fails, the tenant stays open for up to 4 hours. No record is needed to read | Fails open |
| ClickHouse: a row policy that reads a copy of the open accesses | Little to build | A copy can be old: an early end that is not copied leaves the tenant open. No record is needed to read | A second judge, and it fails open |
| ClickHouse asks PostgreSQL at each query | An access ends 10 seconds sooner | ClickHouse holds a standing password of the main database, and each environment needs a role, a password and a way through the network | The nearest one. To be looked at again if the 10 seconds are too long |
| A process that reads ClickHouse for the console | The console gets no login at all | It would hold the key that signs in as every tenant | Its credential reads every tenant without an approval |
| A signature that ClickHouse checks | No table of hashes | ClickHouse holds the secret, and a caller may see parts of a condition | Hashes of random keys give nothing away |
| The key's condition in the view, not in a row policy | One object less | ClickHouse may run the caller's filter first: its error told that another tenant's row was there | Tried, and it leaked |

## Consequences

- **Positive:** taking over the console opens no tenant that has not approved, and nothing is read without a record of that view seconds before. The tenant sees who asked, why, what was read and when it ended. New things to look at are a view each, and the tests attack each new view.
- **Negative:** a read takes two transactions. A column that support needs takes a migration. A tenant without an admin gets no support access until it has one again.
- **Negative:** administrators of the database and of the identity provider can still go around it: they could read tables as the owner, or make themselves a tenant admin. Few people hold those rights, for operations and never for support.
- **Negative:** whoever takes the console over while an access is open can, in the 30 seconds after a record, read more of that view than the record says. The 1,000 reads of an access are counted by the console's code, so they bound a mistake and not such an attack. A cursor opened before the end can be read out after it, with the rows of the moment it was opened.
- **Positive:** whoever takes the console over gets no row of ClickHouse without an open access, and no person keeps a secret for it.
- **Negative:** a key given out before an end opens for up to 10 more seconds, to whoever kept it. The console itself shows nothing after the end. A clock of ClickHouse that is behind PostgreSQL's makes it longer by as much.
- **Negative:** the numbers open up to about a minute after the approval, and not while the worker or the scheduler is stopped.
- **Negative:** what a query costs can be seen by who sends it, also how many rows of a table lie beside the tenant's own. No value of another tenant can.
- **Negative:** what was seen on a screen can be remembered or copied. The time limit and the log bound it; they do not prevent it.
- **Follow-ups:** more views, each an issue of its own. Revisit the security key for approvals, and a choice of what to show, if customers ask.
