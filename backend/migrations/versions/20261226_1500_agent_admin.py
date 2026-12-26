"""ingestion: list and revoke Bridge Agents through the API (issue #329).

- `api_rt` may read the columns that `GET /v1/agents` shows and no other: never a certificate's hash or a code's.
- `ingestion.revoke_agent(agent)` ends an agent of the bound tenant: its certificate, the next one that a rotation
  signed and an unused enrolment code act for nobody once it is committed. It answers true when this call revoked the
  agent, false when it was revoked before, and null when the tenant has no such agent.

The function is `SECURITY DEFINER` with a fixed `search_path`, and refuses to run without a bound tenant or as an owner
that row-level security does not bind. `api_rt` may execute it and gets no `UPDATE`: with one on the status it could
make a revoked agent active again.

Revision ID: 9c4e7b1d3f58
Revises: e2b7f4a91c60
Create Date: 2026-12-26 15:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "9c4e7b1d3f58"
down_revision: str | Sequence[str] | None = "e2b7f4a91c60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LISTED = "id, name, status, version, last_seen_at, certificate_expires_at"

# An enrolment, a rotation or a first use of the next certificate at the same moment holds the row: the update waits
# for it and then reads the row again, so whatever it made is ended too. The other way round, those take only a
# pending or an active agent and find none.
REVOKE = """
CREATE FUNCTION ingestion.revoke_agent(agent uuid)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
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
    UPDATE ingestion.agents a
    SET status = 'revoked', revoked_at = now(),
        enrolment_code_sha256 = NULL, enrolment_expires_at = NULL,
        next_certificate_sha256 = NULL, next_certificate_expires_at = NULL
    WHERE a.tenant_id = tenant AND a.id = agent AND a.status <> 'revoked';
    IF FOUND THEN
        RETURN true;
    END IF;
    IF EXISTS (SELECT 1 FROM ingestion.agents a WHERE a.tenant_id = tenant AND a.id = agent) THEN
        RETURN false;
    END IF;
    RETURN NULL;
END
$$
"""


def upgrade() -> None:
    op.execute(f"GRANT SELECT ({LISTED}) ON ingestion.agents TO api_rt")
    op.execute(REVOKE)
    op.execute("REVOKE ALL ON FUNCTION ingestion.revoke_agent(uuid) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION ingestion.revoke_agent(uuid) TO api_rt")


def downgrade() -> None:
    op.execute("DROP FUNCTION ingestion.revoke_agent(uuid)")
    op.execute(f"REVOKE SELECT ({LISTED}) ON ingestion.agents FROM api_rt")  # noqa: S608 - the names above
