"""inventory: a tenant's ABC / XYZ limits and default service levels (06-inventory-optimization §5; #111).

`inventory.segmentation_settings` holds every version a tenant saved. A tenant table under forced RLS. The API inserts
and reads, the worker reads, and nobody updates or deletes: a forecast run uses the last version recorded before it
was registered. A tenant without a row has the defaults in the code.

Revision ID: 6c2e9a4f7b13
Revises: 5b8e2d6f0a94
Create Date: 2026-12-25 11:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "6c2e9a4f7b13"
down_revision: str | Sequence[str] | None = "5b8e2d6f0a94"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA inventory")
    op.execute("GRANT USAGE ON SCHEMA inventory TO api_rt, worker_rt")
    op.execute(
        """
        CREATE TABLE inventory.segmentation_settings (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            a_share double precision NOT NULL,
            b_share double precision NOT NULL,
            x_limit double precision NOT NULL,
            y_limit double precision NOT NULL,
            service_levels jsonb NOT NULL CHECK (jsonb_typeof(service_levels) = 'object'),
            recorded_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, id),
            CHECK (0 < a_share AND a_share < b_share AND b_share < 1),
            CHECK (0 < x_limit AND x_limit < y_limit)
        )
        """
    )
    op.execute(
        "CREATE INDEX segmentation_settings_newest"
        " ON inventory.segmentation_settings (tenant_id, recorded_at DESC, id DESC)"
    )
    for statement in tenant_isolation_statements("segmentation_settings", schema="inventory"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT ON inventory.segmentation_settings TO api_rt")
    op.execute("GRANT SELECT ON inventory.segmentation_settings TO worker_rt")


def downgrade() -> None:
    op.execute("DROP TABLE inventory.segmentation_settings")
    op.execute("DROP SCHEMA inventory")  # fails, rather than drop it too, if anything else is in the schema
