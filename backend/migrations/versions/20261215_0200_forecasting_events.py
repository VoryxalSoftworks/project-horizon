"""forecasting: a tenant's events, for the calendar features of its runs (04-forecasting-engine §5.1; #98).

`forecasting.events` holds one event: its kind, name, first and last day, and the locations it applies to (none:
every location). A tenant table under forced RLS. The API inserts and reads, and deletes by setting `deleted_at`
(the only column it may update); the worker reads. A row never changes otherwise, so a run reads the events known
at its as-of date. Reads go by first day, and a run by the days its window touches.

Revision ID: 8f2d4b6a1c93
Revises: 5e1c7a9b3d20
Create Date: 2026-12-15 02:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "8f2d4b6a1c93"
down_revision: str | Sequence[str] | None = "5e1c7a9b3d20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        r"""
        CREATE TABLE forecasting.events (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            kind text NOT NULL CHECK (kind IN ('holiday', 'promotion', 'campaign', 'closure', 'other')),
            name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200 AND name ~ '\S'),
            starts_on date NOT NULL,
            ends_on date NOT NULL,
            location_codes text[] NOT NULL DEFAULT '{}' CHECK (cardinality(location_codes) <= 1000),
            recorded_at timestamptz NOT NULL DEFAULT now(),
            deleted_at timestamptz CHECK (deleted_at >= recorded_at),
            PRIMARY KEY (tenant_id, id),
            CHECK (ends_on >= starts_on AND ends_on - starts_on < 367)
        )
        """
    )
    op.execute("CREATE INDEX events_by_first_day ON forecasting.events (tenant_id, starts_on, id)")
    # Lists and the limit count the events not deleted; a run reads deleted ones too, by the index above.
    op.execute(
        "CREATE INDEX active_events_by_first_day ON forecasting.events (tenant_id, starts_on, id)"
        " WHERE deleted_at IS NULL"
    )
    for statement in tenant_isolation_statements("events", schema="forecasting"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT ON forecasting.events TO api_rt")
    op.execute("GRANT UPDATE (deleted_at) ON forecasting.events TO api_rt")
    op.execute("GRANT SELECT ON forecasting.events TO worker_rt")


def downgrade() -> None:
    op.execute("DROP TABLE forecasting.events")
