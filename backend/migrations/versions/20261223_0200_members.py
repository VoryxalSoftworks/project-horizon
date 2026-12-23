"""tenancy: a tenant's members, their invitations and the changes asked for (issue #77, ADR-0023).

`tenancy.members` is what the API can say about the tenant's users: Keycloak stays the authority on who may sign in and
with which roles. Only the identity worker (`identity_rt`) and the operator's member commands write it.
`tenancy.member_changes` holds what the API asks of that worker: the API inserts a change and reads its outcome.

Both are tenant tables under forced RLS. A removed member's row is deleted, and a finished change keeps no e-mail:
the audit log, which holds ids only, is the lasting record.

Revision ID: 9c3e7a1d5b28
Revises: 7e2c9b4d1f58
Create Date: 2026-12-23 02:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9c3e7a1d5b28"
down_revision: str | Sequence[str] | None = "7e2c9b4d1f58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EMAIL = "text CHECK (char_length(email) BETWEEN 3 AND 254 AND email = lower(email))"
LOCALE = "text CHECK (locale IN ('pt-BR', 'en'))"
ROLES = (
    "text[] CHECK ({0} <@ ARRAY['tenant-admin', 'planning-admin', 'demand-planner', 'supply-planner',"
    " 'contributor', 'approver', 'viewer'])"
)
# Column privileges: what the worker finds out about a change, never what was asked.
OUTCOME = "status, error_code, finished_at, email, member_id, invited_at"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE tenancy.members (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            user_id text NOT NULL CHECK (user_id <> ''),
            email {EMAIL},
            locale {LOCALE},
            roles {ROLES.format("roles")} NOT NULL,
            state text NOT NULL CHECK (state IN ('invited', 'active', 'disabled')),
            expires_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, user_id),
            UNIQUE (tenant_id, email),
            CHECK ((state = 'invited') = (expires_at IS NOT NULL))
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE tenancy.member_changes (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            member_id uuid NOT NULL,
            kind text NOT NULL CHECK (kind IN ('invite', 'accept', 'roles', 'remove')),
            email {EMAIL},
            locale {LOCALE},
            roles {ROLES.format("roles")},
            roles_before {ROLES.format("roles_before")},
            requested_by text NOT NULL CHECK (requested_by <> ''),
            status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
            error_code text CHECK (error_code ~ '^[a-z][a-z0-9_]{{0,63}}$'),
            created_at timestamptz NOT NULL DEFAULT now(),
            invited_at timestamptz,
            finished_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            CHECK ((status = 'running') = (finished_at IS NULL)),
            CHECK ((status = 'failed') = (error_code IS NOT NULL)),
            CHECK (invited_at IS NULL OR kind = 'invite'),
            CHECK (kind <> 'invite' OR (locale IS NOT NULL AND roles IS NOT NULL)),
            CHECK (kind <> 'roles' OR (roles IS NOT NULL AND roles_before IS NOT NULL))
            -- No key to members: a change outlives the member it removed.
        )
        """
    )
    for table in ("members", "member_changes"):
        for statement in tenant_isolation_statements(table, schema="tenancy"):
            op.execute(statement)
    op.execute("GRANT SELECT ON tenancy.members TO api_rt")
    op.execute("GRANT SELECT, INSERT ON tenancy.member_changes TO api_rt")
    for schema in ("tenancy", "audit", "platform"):
        op.execute(f"GRANT USAGE ON SCHEMA {schema} TO identity_rt")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON tenancy.members TO identity_rt")
    op.execute("GRANT SELECT ON tenancy.member_changes TO identity_rt")
    op.execute(f"GRANT UPDATE ({OUTCOME}) ON tenancy.member_changes TO identity_rt")
    op.execute("GRANT INSERT ON audit.events TO identity_rt")
    op.execute("GRANT SELECT, INSERT ON platform.grant_runs TO identity_rt")


def downgrade() -> None:
    op.execute("REVOKE SELECT, INSERT ON platform.grant_runs FROM identity_rt")
    op.execute("REVOKE INSERT ON audit.events FROM identity_rt")
    op.execute("DROP TABLE tenancy.member_changes")
    op.execute("DROP TABLE tenancy.members")
    for schema in ("tenancy", "audit", "platform"):
        op.execute(f"REVOKE USAGE ON SCHEMA {schema} FROM identity_rt")
