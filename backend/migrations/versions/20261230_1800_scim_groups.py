"""tenancy: the groups that a tenant's directory sends over SCIM, and whose roles they change (issue #591, ADR-0035).

- `tenancy.scim_groups` has the groups. One that was deleted, or the old name of one that was renamed, stays with
  `deleted_at` while a pair of group and role of the SSO connection names it: SCIM did send it.
- `tenancy.scim_group_members` has who is in them. It has no foreign key to `scim_users`: checking one would wait for
  the identity worker, which holds a person's row while Keycloak answers. The daily run deletes what is left over.
- `tenancy.scim_group_changes` has what the identity worker still has to look at, a row for each person. The API writes
  the roles they may have left or joined. `taking`, `signing_out` and `tried_at` are the worker's alone: they say what
  it had begun, so that a retry ends the sessions of somebody whose role is already gone.
- `tenancy.sso_connections.earlier_pairs` has every list of pairs that Keycloak can still have while the last change is
  not made: `pairs` are the ones asked for, and stay when a change fails. Empty says that nothing is known, as for a
  connection whose last change was not made when this revision came.

Tenant tables under forced RLS. It only adds, and depends on nothing that another open branch adds.

Revision ID: 9d2c47e8b1f5
Revises: 9e4a7c2f1b58
Create Date: 2026-12-30 18:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9d2c47e8b1f5"
down_revision: str | Sequence[str] | None = "9e4a7c2f1b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("scim_groups", "scim_group_members", "scim_group_changes")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE tenancy.scim_groups (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            display_name text NOT NULL CHECK (char_length(display_name) BETWEEN 1 AND 256),
            external_id text CHECK (char_length(external_id) BETWEEN 1 AND 256),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            deleted_at timestamptz,
            PRIMARY KEY (tenant_id, id)
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX scim_groups_external_id ON tenancy.scim_groups (tenant_id, external_id) "
        "WHERE deleted_at IS NULL"
    )
    # Without an id of the directory's, the name says which group it is.
    op.execute(
        "CREATE UNIQUE INDEX scim_groups_name ON tenancy.scim_groups (tenant_id, display_name) "
        "WHERE deleted_at IS NULL AND external_id IS NULL"
    )
    op.execute("CREATE INDEX scim_groups_found_by_name ON tenancy.scim_groups (tenant_id, lower(display_name))")
    op.execute(
        """
        CREATE TABLE tenancy.scim_group_members (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            group_id uuid NOT NULL,
            user_id uuid NOT NULL,
            PRIMARY KEY (tenant_id, group_id, user_id),
            FOREIGN KEY (tenant_id, group_id) REFERENCES tenancy.scim_groups (tenant_id, id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX scim_group_members_user ON tenancy.scim_group_members (tenant_id, user_id)")
    op.execute(
        """
        CREATE TABLE tenancy.scim_group_changes (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            user_id uuid NOT NULL,
            left_roles text[] NOT NULL,
            joined_roles text[] NOT NULL,
            changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            taking text[] NOT NULL DEFAULT '{}',
            signing_out boolean NOT NULL DEFAULT false,
            tried_at timestamptz,
            PRIMARY KEY (tenant_id, user_id)
        )
        """
    )
    for table in TABLES:
        for statement in tenant_isolation_statements(table, schema="tenancy"):
            op.execute(statement)
    op.execute(
        "GRANT SELECT, INSERT, DELETE, UPDATE (display_name, external_id, updated_at, deleted_at) "
        "ON tenancy.scim_groups TO api_rt"
    )
    op.execute("GRANT SELECT, INSERT, DELETE ON tenancy.scim_group_members TO api_rt")
    op.execute(
        "GRANT SELECT, DELETE, INSERT (tenant_id, user_id, left_roles, joined_roles, changed_at), "
        "UPDATE (left_roles, joined_roles, changed_at) ON tenancy.scim_group_changes TO api_rt"
    )
    op.execute("GRANT SELECT, DELETE ON tenancy.scim_groups, tenancy.scim_group_members TO identity_rt")
    op.execute(
        "GRANT SELECT, DELETE, UPDATE (taking, signing_out, tried_at) ON tenancy.scim_group_changes TO identity_rt"
    )
    op.execute("GRANT SELECT, DELETE ON tenancy.scim_group_members, tenancy.scim_group_changes TO subject_rt")

    op.execute("SET LOCAL lock_timeout = '5s'")  # the identity worker reads the table while Keycloak answers
    op.execute("ALTER TABLE tenancy.sso_connections ADD COLUMN earlier_pairs jsonb NOT NULL DEFAULT '[]'")
    op.execute(
        "GRANT SELECT (earlier_pairs), INSERT (earlier_pairs), UPDATE (earlier_pairs) "
        "ON tenancy.sso_connections TO api_rt"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE tenancy.sso_connections DROP COLUMN earlier_pairs")
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE tenancy.{table}")
