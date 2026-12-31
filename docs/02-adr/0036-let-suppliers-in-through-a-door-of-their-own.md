# ADR-0036: Let suppliers in through a door of their own

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) |
| **Date** | 2026-12-30 |
| **Deciders** | Recorded in [#145](https://github.com/VoryxalSoftworks/project-horizon/issues/145) |
| **Related** | [08 §2.4, §4](../01-architecture/08-multi-tenancy-and-security.md#24-people-of-suppliers) · [ADR-0004](0004-postgresql-system-of-record.md) · [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) · [ADR-0027](0027-answer-data-subjects-with-operator-commands.md) · [ADR-0031](0031-platform-admins-and-the-admin-console.md) · [ADR-0034](0034-support-access-approved-by-the-tenant.md) |

## Context

Customers send forecasts to their suppliers as files. In the product, somebody from outside the company has to read a part of the plan, and nothing else.

- **Much of the product takes "member of the organization" to mean "one of the company's people":** the daily comparison of members, planner seats, mentions, single sign-on, SCIM, notices.
- **Roles belong to the account** (08 §3), so an address with an account in one tenant is refused in another. A supplier with two customers could work with only one of them.
- **A number that somebody outside has read cannot be taken back.**
- **The tenant of a request cannot come from the token.** A person reads for several customers and chooses one, so the tenant is in the path, and something else has to vouch for it.

## Decision

1. **Another kind of identity.** Suppliers' people have accounts in a realm of their own, `horizon-suppliers`, made by invitation only, with a second factor. They are never members of a tenant. Two people decide: `suppliers.manage` lets somebody in, `supplier_shares.manage` says what is sent. An API key can hold neither.
2. **A service of its own,** `horizon_portal`, with its own contract and the database role `supplier_rt`. Every other route of the product refuses its tokens, since the issuer is another.
3. **The role reaches functions and no table or view.** The five functions of the schema `supplier_portal` answer the person that the transaction names. At every statement, and by its own clock, the database asks for an accepted access that has not ended, a supplier in use and an active tenant.
4. **Copies, never the live plan.** A planner prepares a copy of the published plan, looks at it, and sends it. The database keeps it as it was sent: a copy is ready only with all its lines, and nothing of it changes afterwards.
5. **One more place that makes a tenant context** (amends ADR-0016): `horizon_portal.identity`, from the id in the path, through `horizon.core.portal_context`, which an import contract lets nobody else use. The verified token says who the person is, and the database's check vouches for the tenant. The context alone opens nothing.
6. **One more tenant table is read across tenants:** `suppliers.directory`, two ids a row, which says which customers a person has. It keeps the usual policy, and one more shows the owner's functions the rows of the person that the transaction names. The guard on tenant tables accepts exactly that policy on exactly that table. It is the second exception, after `core.due_work`.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Members with a role `supplier` | Little to build | One customer an address; seats, mentions, SSO and SCIM each need an exception; routes open to every signed-in user let them in, and so does every future mistake | The refusal would be a list of exceptions |
| A link with a secret, without an account | Nothing to sign in to | Whoever has the link reads; nobody knows who did; an end means a new link for all | No second factor and no person |
| The portal reads the plan live, with a filter | Always current | A draft or a wrong filter reaches somebody outside at once, the portal needs a way to ClickHouse, and a commitment would be to a number that moves | What was sent has to stay as it was seen |
| Views for the portal, as support has (ADR-0034) | One pattern for both | The plan of a query on a view belongs to who asks: `EXPLAIN ANALYZE` counts the rows that the view hides, of other suppliers and tenants | A function shows its answer and not its plan |
| The portal checks the access in its code | No functions | Whoever takes it over reads every tenant's copies, also closed ones, and a forgotten check shows data | The database can check it at little cost |
| Open registration, with a request to the customer | The identity worker needs no second client | Anybody makes accounts and sends mail from our address | Invitations are enough |

## Consequences

- **Positive:** nothing of the product that exists had to learn about people from outside. One account works for several customers, and an end of access holds at the next statement, whatever the token says.
- **Positive:** a plan that changes, a draft and an edit under way never reach a supplier.
- **Negative:** a realm, a process and a database role more. A new thing to show takes a function in a migration.
- **Negative:** whoever takes the portal's process over can name any person, and so read the open copies of every tenant. No plan, stock, sale or closed copy, since the role cannot reach them. Deciding what goes in a copy is therefore the limit that counts most.
- **Negative, still open:** PostgreSQL lets every role, `supplier_rt` too, write large objects and take advisory locks. This shows no data. It would let whoever took the portal over fill the disk or hold up a tenant's changes. Only an administrator of the server can revoke the functions: a migration runs as the owner of the schemas, whose `REVOKE` changes nothing. It has to be done before the role gets a login in a deployed environment, and is a criterion of the issue that deploys the portal.
- **Negative, still open:** the service has no rate limit of its own. The product's needs Valkey, which holds the tenants' cached data and which the portal must not reach. A statement stops after 5 seconds and a page has at most 200 lines; limits by address and by person come with the deployment.
- **Negative:** a planner can still choose the wrong items or the wrong supplier. The copy is looked at before it is sent; no check can do more.
- **Follow-ups:** the screens of both sides, the commitments of suppliers, the deployment and the commitments beside purchase suggestions are issues of their own (`p3-cpfr-*` in the roadmap).
