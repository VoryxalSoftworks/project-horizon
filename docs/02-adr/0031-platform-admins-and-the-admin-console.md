# ADR-0031: Give platform admins a realm and a console process of their own

| | |
|---|---|
| **Status** | Accepted, amended by [ADR-0034](0034-support-access-approved-by-the-tenant.md). Amends [ADR-0021](0021-operator-tenant-context.md). Points 3 and 5 amended in [#550](https://github.com/VoryxalSoftworks/project-horizon/issues/550), which built the provisioner. Point 5 amended again in [#608](https://github.com/VoryxalSoftworks/project-horizon/issues/608), which took ClickHouse away from it |
| **Date** | 2026-12-28 |
| **Deciders** | Recorded in [#114](https://github.com/VoryxalSoftworks/project-horizon/issues/114) |
| **Related** | [08 §2 to §4, §10](../01-architecture/08-multi-tenancy-and-security.md#2-identity) · [ADR-0011](0011-keycloak-identity.md) · [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) · [ADR-0021](0021-operator-tenant-context.md) · [ADR-0023](0023-identity-worker.md) |

## Context

The Horizon team manages tenants with operator commands. A command is audited by its name, not by who ran it, and whoever may run one has the database credentials of the job. An internal admin console needs a person who signs in, and a process that acts for every tenant.

- **Who.** Two clients of the customers' realm already reach every user of it: `horizon-provisioner` disables and changes accounts, and `horizon-members` also maps roles (ADR-0023). If a platform admin were a role in that realm, whoever took over the identity worker could make one.
- **Which process.** Creating a tenant takes the provisioner's secret, the ClickHouse administrator and the right to create tenants' keys. No process that serves requests holds them (ADR-0021).
- **Listing tenants.** The tenants table is readable one tenant at a time, under forced row-level security.

## Decision

1. **A platform admin is a person of the Horizon team with an account in a realm of its own, `horizon-platform`.** Only a Keycloak administrator makes the account. Everyone signs in with a password and a security key or passkey, with user verification. There is no OTP, identity provider, self-registration or reset by e-mail, and no client gets a token for a password alone, Keycloak's built-in `admin-cli` included. There is one role, `platform-admin`. The two realms are different issuers with different audiences, so a token of one is refused where the other's is asked for. The console also checks that the token was issued to its own web client.
2. **The console is a process of its own, `horizon_console`, reached only from the private network.** Its database role, `console_rt`, reads the directory of tenants (id, slug, name, status, creation date) through one policy for `SELECT` on `tenancy.tenants`, and plans and usage counts of one tenant at a time. It has no grant on a table with business data. The process refuses to start with the credential of another one: Keycloak's administrators, ClickHouse, the lake, the cache, Temporal, or the grant key.
3. **It makes the tenant context of the tenant in the path** with `operator_context`, as operator commands do. What vouches for the id is the verified token of the platform admin. Only `horizon.entrypoints.admin`, `horizon_console.identity` and, since #550, `horizon.entrypoints.provisioner` may import it. The provisioner makes the context of the tenant it has just created, to enrol it. What vouches for that id is the request, which only `console_rt` may insert.
4. **Each change is in the log of the tenant concerned**, in the transaction of the change, with the actor type `platform_admin` and the person's id in the realm. The tenant's admins see it. They do not see an address or a browser, which would be the team's.
5. **Creating a tenant from the console** takes a third process. The console only records a request. A provisioner, which takes no network requests, reads that table, checks the slug and the name again, and alone holds the credentials of the identity provider and the right to create keys. It does not start through Temporal: a workflow needs the grant of a tenant that exists, and whatever can start workflows could then create tenants. As built in #550 and changed in #608:
   - **It holds nothing of ClickHouse** (#608): no user, no address, and not the key from which the passwords there are derived. It asks for the tenant's two users with a row of `core.due_work`. The scheduler starts a workflow, the `billing` worker, which holds that key anyway, makes them, and says so in `tenancy.clickhouse_users`, which only it writes. A request is `done` once that row is there.
   - **Why not with the hash of the password.** Whoever makes a user chooses its password, and nothing can check that it was the right one. A provisioner that is taken over could then read each tenant made from then on.
   - **The worker does it with a user that can do only this,** `<database>_tenant_users`: it creates users named `t_*` and gives them the two roles of tenants. It cannot change a user, and it sees no row. Its password is derived like the others, so every runtime with the key could sign in as it. They can sign in as every tenant's user already.
   - **A user reads only under the name of its tenant.** A row policy on the whole database compares the name with the tenant in the user's setting, so a user made under another name, or given a tenant's role, reads nothing. The pinned version of ClickHouse (26.8) lets a policy do this and limits the making of users by name; tests hold both, since its documentation says neither in full.
   - **Some reach stays with whoever holds the key,** since ClickHouse cannot limit it by name: to give the two roles of tenants to any user, and to take them from any. Taking them away would stop tenants' reads until an operator gives them back (`admin clickhouse-identities`).
   - **At most 50 requests are begun in 24 hours,** which the provisioner counts, and at most 20 wait, which a trigger of the table counts. So a console that is taken over passes neither.
   - **The provisioner touches no tenant that a request did not make.** The transaction that makes a tenant marks its request, and without that mark a slug that exists is taken, whatever name the request gives.
   - **The request is the record of who asked** until there is a tenant. The console cannot change or delete one.
6. **Reading a tenant's data** is not part of the console. Support access will need a request that a tenant admin approves, for at most 4 hours, read-only, audited and visible to the tenant. How its context is made gets an ADR of its own.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| A `platform-admin` role in the customers' realm | One realm to run | Two services can change any user there, so either could make a platform admin | A stolen service secret would reach every tenant's plan |
| Console routes in the `api` process | No new process | The pods that face the internet would list every tenant and change any plan | Widens what a taken-over API pod reaches |
| The console holds the credentials that create tenants | Creation is done when the request answers | A web process taken over could change any organization, and with it which tenant a token names | Breaks ADR-0021's guarantee |
| Operator commands only | Nothing to build | Nobody knows which person ran one, and running one takes the database's credentials | Not audited by person |
| The provisioner makes the ClickHouse users, with hashes that another process gives it | One process does every step | It chooses the password of each new user, so it could read every tenant made from then on | A second process would have to set each password again |
| A directory table without row-level security, as `core.due_work` | No policy that shows every row | A second copy of names and statuses to keep in step | One read-only policy for one role does the same |

## Consequences

- **Positive:** the log names a person. Changing a plan no longer takes database credentials. The console can be taken over without a tenant's data being readable.
- **Negative:** one more realm, process and database role to run. A platform admin who loses the key needs a Keycloak administrator.
- **Negative:** one policy shows a role more than the bound tenant. A test fails when another table or role gets one.
- **Negative:** a stolen platform-admin session can read every customer's name, plan and usage, and change any plan. A smaller plan shortens how long frozen plans are kept, but none is deleted for 30 days after a change, the event holds what it replaced, and the years agreed in a contract cannot be changed in the console. Limits only warn.
- **Negative:** the provisioner is always on and holds what until #550 only short jobs held. Whoever takes it over can change any organization, and with it which tenant a token names. They can disable, change or delete users of the customers' realm, as whoever holds `horizon-provisioner` can (ADR-0021). In PostgreSQL they can read which tenants there are and what is due for each, write events in any tenant's log, and create tenants. With none of its credentials used directly do they read or delete a projection ([#608](https://github.com/VoryxalSoftworks/project-horizon/issues/608)). The identity provider stays a way around: who decides which tenant a token names could sign in to the product as a user of it, through the API and with its log. They can give the keys of tenants made from then on a policy of their choice, since what creates a key says its policy; the keys that exist they can neither use nor change ([#589](https://github.com/VoryxalSoftworks/project-horizon/issues/589)). It has no way in from the network, holds no ClickHouse, no lake, no Temporal and no grant key, and runs nothing else.
- **Negative:** creating a tenant from the console needs the scheduler and the `billing` worker too, and waits up to 30 seconds for the scheduler's next look.
- **Operator commands stay**, for what the console does not do and for when it is down.
- **Follow-ups:** the console's web app and its private address, feature flags per tenant, the deployment of the provisioner, and support access, each an issue of its own. Revisit the single role when somebody needs to read without changing.
