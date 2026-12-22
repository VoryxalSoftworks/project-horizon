"""Delivery of outbox events (02-data-platform §5, issue #271).

- `core.outbox` gains `attempts`, `parked_at` and `failure`. `attempts` counts dispatcher runs whose delivery of the
  event failed; after enough of them the event is parked, kept and counted, and the events after it go on.
  `failure` is an exception class name, never a message. The pending index skips
  parked events, and a partial index on `dispatched_at` serves the purge of delivered events.
- An `AFTER INSERT` trigger makes the tenant's `('outbox-dispatch', 'events')` row of `core.due_work` due now, so
  the scheduler starts the tenant's dispatcher (ADR-0020). It is `SECURITY DEFINER`, with a fixed `search_path`,
  and writes only rows of that kind for the tenants of the inserted events. A writer of events therefore needs no
  grant on `core.due_work`, a table without RLS. Setting the due time on every insert also moves a row the
  scheduler holds, so the scheduler does not drop it after its start: an event written meanwhile is not left.
- `core.consumed_events`: which consumer took which event, written in the transaction of the consumer's effect,
  so a repeated delivery has one effect. A tenant table under forced RLS.
- Grants, by column where a table grant would be wider: `worker_rt` may update the delivery columns only (not the
  topic, payload or times of an event) and delete delivered events only (a restrictive policy). `api_rt` may read
  the ids and times of outbox events, not their payloads: the scheduler, as the API, looks at a tenant's oldest
  pending event. `worker_rt` records consumed events.
- Events written before this migration have no due row: the owner is bound by forced RLS and cannot list them
  across tenants. Their tenant's next event makes the row due, and the dispatcher then delivers them too. No
  module consumes an event yet, so nothing waits on them.

Revision ID: 5c8e1f3a7b92
Revises: 4b8e2d6f1a93
Create Date: 2026-12-16 15:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5c8e1f3a7b92"
down_revision: str | Sequence[str] | None = "4b8e2d6f1a93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DUE = """
CREATE FUNCTION core.outbox_due() RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
    SELECT DISTINCT i.tenant_id, 'outbox-dispatch', 'events', now() FROM inserted i
    ON CONFLICT (tenant_id, kind, item_id)
    DO UPDATE SET due_at = EXCLUDED.due_at, leased_until = NULL;
    RETURN NULL;
END
$$
"""


def upgrade() -> None:
    op.execute(
        "ALTER TABLE core.outbox "
        "ADD COLUMN attempts smallint NOT NULL DEFAULT 0 CHECK (attempts >= 0), "
        "ADD COLUMN parked_at timestamptz CHECK (parked_at >= created_at), "
        "ADD COLUMN failure text CHECK (failure ~ '^[A-Za-z_][A-Za-z0-9_.]{0,127}$'), "
        "ADD CONSTRAINT outbox_parked_or_dispatched CHECK (parked_at IS NULL OR dispatched_at IS NULL), "
        "ADD CONSTRAINT outbox_failure_when_parked CHECK ((parked_at IS NULL) = (failure IS NULL))"
    )
    op.execute("DROP INDEX core.outbox_pending")
    # The dispatcher reads each tenant's pending events, oldest first; parked ones are left out.
    op.execute(
        "CREATE INDEX outbox_pending ON core.outbox (tenant_id, created_at, event_id) "
        "WHERE dispatched_at IS NULL AND parked_at IS NULL"
    )
    op.execute(
        "CREATE INDEX outbox_dispatched ON core.outbox (tenant_id, dispatched_at) WHERE dispatched_at IS NOT NULL"
    )
    op.execute(DUE)
    op.execute("REVOKE ALL ON FUNCTION core.outbox_due() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER outbox_due AFTER INSERT ON core.outbox "
        "REFERENCING NEW TABLE AS inserted FOR EACH STATEMENT EXECUTE FUNCTION core.outbox_due()"
    )

    op.execute(
        """
        CREATE TABLE core.consumed_events (
            tenant_id uuid NOT NULL,
            consumer text NOT NULL CHECK (consumer ~ '^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$'),
            event_id uuid NOT NULL,
            consumed_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, consumer, event_id)
        )
        """
    )
    op.execute("CREATE INDEX consumed_events_age ON core.consumed_events (tenant_id, consumed_at)")
    for statement in tenant_isolation_statements("consumed_events", schema="core"):
        op.execute(statement)

    op.execute("GRANT UPDATE (dispatched_at, attempts, parked_at, failure), DELETE ON core.outbox TO worker_rt")
    # Only a delivered event may be deleted: the purge. A pending or parked one stays whatever a runtime does.
    op.execute(
        "CREATE POLICY delete_delivered ON core.outbox AS RESTRICTIVE FOR DELETE USING (dispatched_at IS NOT NULL)"
    )
    op.execute("GRANT SELECT (tenant_id, event_id, created_at, dispatched_at, parked_at) ON core.outbox TO api_rt")
    op.execute("GRANT SELECT, INSERT, DELETE ON core.consumed_events TO worker_rt")


def downgrade() -> None:
    op.execute("DROP TABLE core.consumed_events")
    op.execute("DROP TRIGGER outbox_due ON core.outbox")
    op.execute("DROP FUNCTION core.outbox_due()")
    op.execute("REVOKE SELECT (tenant_id, event_id, created_at, dispatched_at, parked_at) ON core.outbox FROM api_rt")
    op.execute("DROP POLICY delete_delivered ON core.outbox")
    op.execute("REVOKE UPDATE (dispatched_at, attempts, parked_at, failure), DELETE ON core.outbox FROM worker_rt")
    op.execute("DROP INDEX core.outbox_dispatched")
    op.execute("DROP INDEX core.outbox_pending")
    op.execute("CREATE INDEX outbox_pending ON core.outbox (tenant_id, created_at) WHERE dispatched_at IS NULL")
    op.execute(
        "ALTER TABLE core.outbox DROP CONSTRAINT outbox_failure_when_parked, "
        "DROP CONSTRAINT outbox_parked_or_dispatched, DROP COLUMN failure, DROP COLUMN parked_at, DROP COLUMN attempts"
    )
