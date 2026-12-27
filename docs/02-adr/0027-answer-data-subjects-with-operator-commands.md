# ADR-0027: Answer data subject requests with operator commands and one declaration of personal data

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0021](0021-operator-tenant-context.md) |
| **Date** | 2026-12-25 |
| **Deciders** | Recorded in [#465](https://github.com/VoryxalSoftworks/project-horizon/issues/465) and [#121](https://github.com/VoryxalSoftworks/project-horizon/issues/121) |
| **Related** | [08 §4.3, §8](../01-architecture/08-multi-tenancy-and-security.md#8-lgpd-and-privacy) · [ADR-0023](0023-identity-worker.md) · [Data subject requests](../04-operations/data-subject-requests.md) |

## Context

A user may ask for their data, its correction or its deletion, and the law sets deadlines. Horizon is the controller of its users' account data (08 §8). That data is in Keycloak and in a dozen tables of every tenant the user is or was in, and a new table can add to it without anyone noticing. A deletion cannot be undone, and an answer sent to the wrong person is itself a leak.

ADR-0021 asks to be revisited when operator commands read or change more than memberships.

## Decision

1. **Three operator commands**, `user-export`, `user-correct` and `user-delete`, for one user at a time. A person decides first ([runbook](../04-operations/data-subject-requests.md)). There is no route and no button.
2. **One declaration, `horizon.core.personal_data`.** It names every column that can hold something of a user, and what a deletion does with it: delete, clear, or keep for a stated reason and time. The commands run from it. A test compares it with the database's catalog, so a new column that can hold text fails `ci` until someone decides.
3. **Every tenant is searched**, closed ones too, each in its own transaction under forced RLS. A tenant the user left still has their notices and their id.
4. **A database role of its own, `subject_rt`**, which no running process holds. Of a business record it reads ids, times and who made it, never the content. In Keycloak the commands run as `horizon-provisioner`, whose permissions already include reading, changing and deleting a user: none is added.
5. **Ids stay on business records.** Runs, plans, edits, keys and the audit log keep the user's id. The account and the member row, which say whose id it is, go.
6. **A deletion locks the user out, waits 5.5 minutes** for the last access token to expire, deletes in each tenant, and removes the account last. The account holds the address the other rows are found by, so a command that stopped is completed by running it again. The user's e-mail must match the id.
7. **The last tenant admin is refused**, unless the operator says to go on: a customer who names nobody cannot block a person's request for good.
8. **Personal data goes through files**, never through arguments or output, which shells, job definitions and logs keep.
9. **The realm keeps the user name equal to the e-mail** (`registrationEmailAsUsername`). Keycloak refuses an operator's change of a user name otherwise, and an invited account's user name is its old address.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| A self-service screen | The user waits for nobody | A stolen session exports or deletes an account; the api would need to delete in Keycloak | The credential stays out of the api pods (ADR-0021). Few requests are expected |
| Widen `identity_rt` | No new role | A worker holds it all day, and it would read the audit log and delete notices | Wider reach for a running process |
| A list of tables in the runbook | No code | Out of date with the next migration | Nothing would notice |
| Replace the ids on business records with a random one | Nothing of the user is left there | Edits and plan versions are immutable, and the audit log is sealed | It breaks the evidence, for an id that leads to nobody |
| `editUsernameAllowed` in the realm | One setting too | Users could change theirs, to someone else's address | It would let one person block another's invitation |

## Consequences

- **Positive:** a request is answered with three commands, and what is kept has a reason next to the code that keeps it.
- **Negative:** a seventh database role to declare in each environment. Whoever adds a column that can hold text declares it.
- **Negative:** within a tenant, `subject_rt` could reach any user's rows; the command, not the database, limits it to one.
- **Negative:** tenant admins read their audit log, so an employer sees that a request was made. The runbook tells the requester first.
- **Negative:** a realm imported before the setting needs it turned on (infra/keycloak/README.md).
- **Comments on plans** (#108): the text is the customer's record, as the reason of an edit is. It names nobody: a mention is a row of its own, which a deletion takes.
- **Follow-ups:** the legal points marked in the runbook, with a lawyer (#121). Revisit self-service if requests become frequent.
