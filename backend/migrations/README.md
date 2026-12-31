# backend/migrations

Alembic migrations for the PostgreSQL system of record. Alembic reads its configuration from `[tool.alembic]` in [`backend/pyproject.toml`](../pyproject.toml), so run it from `backend/`.

The same command runs everywhere; only the `HORIZON_PG_*` settings change ([env.py](env.py)):

| Where | How |
|---|---|
| Locally | `make up`, then `make migrate` (`uv run --directory backend alembic upgrade head`). The settings default to the local stack. |
| CI | The `migrations` job in [`ci.yml`](../../.github/workflows/ci.yml) upgrades an empty database to head, downgrades one step and upgrades again. |
| Deployed | A pre-deploy job runs `alembic upgrade head` before the new pods start. A deployed environment must set `HORIZON_PG_HOST`, `HORIZON_PG_USER` and `HORIZON_PG_PASSWORD`, or the command stops. |

## Roles

Migrations run as `horizon_owner`, the only role that owns schemas and runs DDL. The runtimes connect as `api_rt` and `worker_rt`: `NOBYPASSRLS`, owners of nothing, with only the privileges the migrations grant them ([08 §4.3](../../docs/01-architecture/08-multi-tenancy-and-security.md#43-database-roles-and-runtime-credentials), [`horizon.core.db_roles`](../src/horizon/core/db_roles.py)). Roles belong to the cluster, so no migration creates them: `make up`, the CI `migrations` job and the test session fixture `database_roles` run `python -m horizon.entrypoints.db_roles` first; it refuses any environment but a local one and any server but this machine's. Deployed environments declare the roles in their infrastructure. On the local stack the runtime roles can still connect to the cluster's other databases (`keycloak`, `postgres`) through PostgreSQL's default `CONNECT` grant to PUBLIC, though they can create nothing there. Sandbox's one instance also holds `keycloak` and `temporal`, so revoking `CONNECT` from PUBLIC on those belongs with its managed roles ([#91](https://github.com/VoryxalSoftworks/project-horizon/issues/91)). Locally, env.py connects as `horizon_owner` with its local password; deployed, the migration job mounts only the owner's secret (#90).

## Tenant tables

Every table with a `tenant_id` column needs forced row-level security and the `tenant_isolation` policy, and `tests/migrations` fails on one that lacks them. In the migration that creates it:

```python
from horizon.core.tenant_tables import tenant_isolation_statements


def upgrade() -> None:
    op.create_table(
        "forecast_runs",
        sa.Column("tenant_id", sa.Uuid, nullable=False),
        sa.Column("id", sa.Uuid, primary_key=True),
        ...,
    )
    op.create_index("ix_forecast_runs_tenant_created", "forecast_runs", ["tenant_id", "created_at"])
    for statement in tenant_isolation_statements("forecast_runs"):
        op.execute(statement)
    op.execute('GRANT SELECT, INSERT, UPDATE ON forecast_runs TO "api_rt"')  # only what the runtime needs
```

Every tenant table also needs an index led by `tenant_id` (not partial, not an expression), chosen for how the table is queried: the policy filters every query by `tenant_id`, and without such an index each query of each tenant reads the whole table. `tests/migrations` lists tables without one. On a table that already holds data, build it with `CREATE INDEX CONCURRENTLY` (see below).

Then declare the grants of a new table in a file of its own, `privileges/<schema>_<table>.toml`, with a section for each role as in [`privileges.toml`](privileges.toml), so that two branches do not conflict. A change to the grants of an older table goes where they are declared. `tests/migrations` fails while the database and these files differ, counting grants to PUBLIC, column grants and sequences (`USAGE` for a `serial` or identity column the runtime inserts into). A partitioned table needs the statements on the parent and on every partition, since a partition can be queried directly; the guard lists any partition without them. Materialized views and foreign tables cannot carry this policy, so the guard lists any with a `tenant_id`. The policy is subject to `FORCE`, so even the owner sees no row without `app.tenant_id`; a data migration that must touch every tenant sets it per tenant. Runtimes set the tenant with `SET LOCAL` only (#9): a session-level `SET` survives the commit and would carry the tenant to the next request on a pooled connection. Runtime roles have no `TEMPORARY` privilege; a bulk load that needs temporary tables gets it granted when it arrives.

The tenants table itself, `tenancy.tenants`, holds one row per tenant and is keyed on `id`: its migration calls `tenant_isolation_statements("tenants", schema="tenancy", column="id")`, and a test of its own checks it, since the guards look for `tenant_id`.

Application code reaches a tenant table only inside `UnitOfWork.transaction(context)` (`horizon.core.unit_of_work`), which binds the tenant for that transaction. A connection taken any other way has no tenant and sees no row.

## Writing a migration

1. `uv run --directory backend alembic revision -m "<what changes>"` writes `versions/<YYYYMMDD_HHMM>_<slug>.py`.
2. Write `upgrade()` and a `downgrade()` that undoes it. Follow the [expand / contract rule](../../docs/03-engineering/coding-standards.md#migrations-expand--contract): the previous app version must keep working on the new schema.
3. Check the round trip locally: `alembic upgrade head`, `alembic downgrade -1`, `alembic upgrade head`. `pytest -m integration` does the same on a throwaway database.

Each revision runs in its own transaction. For a statement that cannot run in one, such as `CREATE INDEX CONCURRENTLY`, wrap it in `with op.get_context().autocommit_block():`.

The revisions form one line. If two branches each add one, the second to merge changes its `down_revision` to the other's revision; `tests/migrations` fails while there are two heads.

`alembic upgrade head --sql` prints the SQL without connecting, for review.
