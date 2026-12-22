"""Re-drive of parked outbox events (02-data-platform §5, issue #303).

`core.redrive_outbox(only_topic)` makes the bound tenant's parked events pending again, all of them or those of one
topic, with their retries starting over, and returns how many of each topic. Events keep `created_at`, so the
dispatcher delivers them in their old place, oldest first.

It is `SECURITY DEFINER` with a fixed `search_path`, and refuses to run without a bound tenant or as an owner that
row-level security does not bind. `api_rt`, the role operator commands run as, may execute it and gains no
privilege on `core.outbox`: it still reads ids and times only, and cannot change a topic or a payload or mark an
event delivered.

Revision ID: 3f9b6d1e8a47
Revises: 5c8e1f3a7b92
Create Date: 2026-12-22 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "3f9b6d1e8a47"
down_revision: str | Sequence[str] | None = "5c8e1f3a7b92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REDRIVE = """
CREATE FUNCTION core.redrive_outbox(only_topic text)
RETURNS TABLE (topic text, redriven bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    tenant uuid := NULLIF(current_setting('app.tenant_id', true), '')::uuid;
BEGIN
    IF tenant IS NULL THEN
        RAISE EXCEPTION 'no tenant is bound' USING ERRCODE = '42501';
    END IF;
    -- RLS binds the owner only while it is neither a superuser nor BYPASSRLS: refuse to run otherwise.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'the owner of this function must be bound by row-level security' USING ERRCODE = '42501';
    END IF;
    RETURN QUERY
    WITH pending AS (
        UPDATE core.outbox o SET parked_at = NULL, failure = NULL, attempts = 0
        WHERE o.tenant_id = tenant AND o.parked_at IS NOT NULL AND (only_topic IS NULL OR o.topic = only_topic)
        RETURNING o.topic
    )
    SELECT p.topic, count(*) FROM pending p GROUP BY p.topic ORDER BY p.topic;
END
$$
"""


def upgrade() -> None:
    op.execute(REDRIVE)
    op.execute("REVOKE ALL ON FUNCTION core.redrive_outbox(text) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION core.redrive_outbox(text) TO api_rt")


def downgrade() -> None:
    op.execute("DROP FUNCTION core.redrive_outbox(text)")
