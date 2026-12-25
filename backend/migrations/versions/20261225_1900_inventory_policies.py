"""inventory: the lead times, review periods and service levels of item-locations (06-inventory-optimization §2; #33).

`inventory.policies` holds every version a tenant saved. A tenant table under forced RLS. The API inserts and reads,
the worker reads, and nobody updates or deletes: a forecast run uses, for each item-location, the last version
recorded before it was registered. The row without an item is the tenant's defaults, which have no service level: those
are by segment, in `inventory.segmentation_settings`.

Revision ID: 9d3b7f1c5e28
Revises: c7e1a4d92f56
Create Date: 2026-12-25 19:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9d3b7f1c5e28"
down_revision: str | Sequence[str] | None = "c7e1a4d92f56"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE inventory.policies (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            save_id uuid NOT NULL,
            item_code text NOT NULL,
            location_code text NOT NULL,
            lead_time_days double precision CHECK (lead_time_days BETWEEN 0 AND 3650),
            lead_time_deviation_days double precision CHECK (lead_time_deviation_days BETWEEN 0 AND 3650),
            review_days double precision CHECK (review_days BETWEEN 0 AND 3650),
            service_level double precision CHECK (service_level > 0 AND service_level < 1),
            recorded_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, id),
            CHECK (item_code <> '' OR (location_code = '' AND service_level IS NULL))
        )
        """
    )
    op.execute(
        "CREATE INDEX policies_newest ON inventory.policies"
        " (tenant_id, item_code, location_code, recorded_at DESC, id DESC)"
    )
    for statement in tenant_isolation_statements("policies", schema="inventory"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT ON inventory.policies TO api_rt")
    op.execute("GRANT SELECT ON inventory.policies TO worker_rt")


def downgrade() -> None:
    op.execute("DROP TABLE inventory.policies")
