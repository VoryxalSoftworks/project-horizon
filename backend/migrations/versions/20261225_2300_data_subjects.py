"""tenancy: a database role for data subject requests (issue #465, ADR-0027)

`subject_rt`, which only the operator's `user-export`, `user-correct` and `user-delete` use, reads a user's personal
data and changes what a correction or a deletion changes, one tenant at a time under forced RLS. Of a business record
it reads the ids, the times and who made it: not a plan's name, an edit's reason or a value. It reads the audit log and
adds to it. `horizon.core.personal_data` says what is done with each column.

Revision ID: 2e7b4c9d6a15
Revises: 5d0f8b2e7a13
Create Date: 2026-12-25 23:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "2e7b4c9d6a15"
down_revision: str | Sequence[str] | None = "5d0f8b2e7a13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMAS = "tenancy, audit, identity, notifications, forecasting, planning, webhooks"
CHANGES = "tenant_id, id, member_id, kind, email, roles, roles_before, requested_by, status, created_at"
VERSIONS = (
    "tenant_id, id, created_by, created_at, submitted_by, submitted_at, "
    "published_by, published_at, frozen_by, frozen_at"
)
GRANTS = (
    "SELECT, DELETE, UPDATE (email, updated_at) ON tenancy.members",
    f"SELECT ({CHANGES}), UPDATE (email) ON tenancy.member_changes",
    "SELECT, DELETE ON identity.user_preferences",
    "SELECT, DELETE ON notifications.preferences",
    "SELECT, DELETE ON notifications.notices",
    "SELECT ON notifications.deliveries",
    "SELECT (tenant_id, scope, saved_by, updated_at), UPDATE (saved_by) ON forecasting.run_schedules",
    "SELECT (tenant_id, id, requested_by, created_at) ON forecasting.runs",
    f"SELECT ({VERSIONS}) ON planning.plan_versions",
    "SELECT (tenant_id, id, created_by, created_at) ON planning.adjustments",
    "SELECT (tenant_id, id, created_by, created_at) ON identity.api_keys",
    "SELECT (tenant_id, id, created_by, created_at) ON webhooks.endpoints",
    "SELECT, INSERT ON audit.events",
)


def upgrade() -> None:
    op.execute(f"GRANT USAGE ON SCHEMA {SCHEMAS} TO subject_rt")
    for grant in GRANTS:
        op.execute(f"GRANT {grant} TO subject_rt")


def downgrade() -> None:
    for grant in GRANTS:
        op.execute(f"REVOKE {grant} FROM subject_rt")
    op.execute(f"REVOKE USAGE ON SCHEMA {SCHEMAS} FROM subject_rt")
