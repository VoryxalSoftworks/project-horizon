"""webhooks: a tenant's endpoints and the log of what they were sent (issue #133).

- `webhooks.endpoints` has a row per URL. Its signing secret is encrypted under the tenant's key. `api_rt` writes the
  secret and cannot read it: the trigger `keep_previous_secret` moves the one it replaces, which signs for 24 hours more
  (`SECRET_OVERLAP`).
- `webhooks.deliveries` has a row per event and endpoint: the ids the request carries, the attempts, the last status and
  error code, and how it ended. The worker that dispatches the outbox writes it, the webhooks worker sends it and
  deletes it after its retention. It goes with its endpoint.
- A new delivery makes its tenant's `webhook-delivery` row of `core.due_work` due, as a new notice does for its mail.

Publishing a plan writes an event now, in the API's transaction, so `api_rt` may insert outbox events: only the columns
an event starts with, so it can neither mark one delivered nor park it.

All are tenant tables under forced RLS.

Revision ID: 2b9d7f4c81e6
Revises: c7e1a4d92f56
Create Date: 2026-12-25 15:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "2b9d7f4c81e6"
down_revision: str | Sequence[str] | None = "c7e1a4d92f56"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENTS = "'forecast_run.completed', 'forecast_run.failed', 'plan_version.published'"
SHOWN = "tenant_id, id, url, events, created_by, created_at, failing_since, disabled_at"
WRITE_EVENT = "INSERT (tenant_id, event_id, topic, payload) ON core.outbox"

KEEP_PREVIOUS = """
CREATE FUNCTION webhooks.keep_previous_secret() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    NEW.previous_secret := OLD.secret;
    NEW.previous_secret_key := OLD.secret_key;
    NEW.previous_until := now() + interval '24 hours';
    RETURN NEW;
END
$$
"""

DUE = """
CREATE FUNCTION webhooks.delivery_due() RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
    SELECT DISTINCT i.tenant_id, 'webhook-delivery', 'deliveries', now() FROM inserted i
    ON CONFLICT (tenant_id, kind, item_id)
    DO UPDATE SET due_at = EXCLUDED.due_at, leased_until = NULL;
    RETURN NULL;
END
$$
"""


def upgrade() -> None:
    op.execute("CREATE SCHEMA webhooks")
    op.execute("GRANT USAGE ON SCHEMA webhooks TO api_rt, worker_rt")
    op.execute(
        f"""
        CREATE TABLE webhooks.endpoints (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            url text NOT NULL CHECK (url LIKE 'https://%' AND length(url) <= 2048),
            events text[] NOT NULL CHECK (cardinality(events) > 0 AND events <@ ARRAY[{EVENTS}]),
            secret bytea NOT NULL,
            secret_key bytea NOT NULL,
            previous_secret bytea,
            previous_secret_key bytea,
            previous_until timestamptz,
            created_by text NOT NULL CHECK (created_by <> ''),
            created_at timestamptz NOT NULL DEFAULT now(),
            failing_since timestamptz,
            disabled_at timestamptz,
            PRIMARY KEY (tenant_id, id)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE webhooks.deliveries (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            endpoint_id uuid NOT NULL,
            event_id uuid NOT NULL,
            event_type text NOT NULL CHECK (event_type IN ({EVENTS})),
            event_at timestamptz NOT NULL,
            data jsonb NOT NULL,
            status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'delivered', 'failed')),
            attempts smallint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            next_attempt_at timestamptz NOT NULL DEFAULT now(),
            response_status smallint,
            error_code text CHECK (error_code ~ '^[a-z][a-z0-9_]{{0,63}}$'),
            created_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, endpoint_id, event_id),
            FOREIGN KEY (tenant_id, endpoint_id) REFERENCES webhooks.endpoints (tenant_id, id) ON DELETE CASCADE,
            CHECK ((status = 'pending') = (finished_at IS NULL)),
            CHECK (status <> 'failed' OR error_code IS NOT NULL)
        )
        """
    )
    op.execute(
        "CREATE INDEX deliveries_due ON webhooks.deliveries (tenant_id, next_attempt_at, id) WHERE status = 'pending'"
    )
    op.execute("CREATE INDEX deliveries_age ON webhooks.deliveries (tenant_id, created_at)")
    op.execute("CREATE INDEX deliveries_of_endpoint ON webhooks.deliveries (tenant_id, endpoint_id, id)")
    for table in ("endpoints", "deliveries"):
        for statement in tenant_isolation_statements(table, schema="webhooks"):
            op.execute(statement)

    op.execute(KEEP_PREVIOUS)
    op.execute("REVOKE ALL ON FUNCTION webhooks.keep_previous_secret() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER keep_previous_secret BEFORE UPDATE OF secret ON webhooks.endpoints "
        "FOR EACH ROW EXECUTE FUNCTION webhooks.keep_previous_secret()"
    )
    op.execute(DUE)
    op.execute("REVOKE ALL ON FUNCTION webhooks.delivery_due() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER delivery_due AFTER INSERT ON webhooks.deliveries "
        "REFERENCING NEW TABLE AS inserted FOR EACH STATEMENT EXECUTE FUNCTION webhooks.delivery_due()"
    )

    op.execute(f"GRANT SELECT ({SHOWN}) ON webhooks.endpoints TO api_rt")
    op.execute(
        "GRANT INSERT (tenant_id, id, url, events, secret, secret_key, created_by), "
        "UPDATE (secret, secret_key, failing_since, disabled_at), DELETE ON webhooks.endpoints TO api_rt"
    )
    op.execute("GRANT SELECT ON webhooks.deliveries TO api_rt")  # the log, and the scheduler's look at what is due
    op.execute("GRANT SELECT, UPDATE (failing_since, disabled_at) ON webhooks.endpoints TO worker_rt")
    op.execute(
        "GRANT SELECT, INSERT, DELETE, "
        "UPDATE (status, attempts, next_attempt_at, response_status, error_code, finished_at) "
        "ON webhooks.deliveries TO worker_rt"
    )
    op.execute(f"GRANT {WRITE_EVENT} TO api_rt")


def downgrade() -> None:
    op.execute(f"REVOKE {WRITE_EVENT} FROM api_rt")
    op.execute("DROP TABLE webhooks.deliveries")
    op.execute("DROP TABLE webhooks.endpoints")
    op.execute("DROP FUNCTION webhooks.delivery_due()")
    op.execute("DROP FUNCTION webhooks.keep_previous_secret()")
    op.execute("DROP SCHEMA webhooks")  # fails, rather than drop it too, if anything else is in the schema
    op.execute("DELETE FROM core.due_work WHERE kind = 'webhook-delivery'")
