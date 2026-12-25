"""the demand types of a run loaded for the grid (issue #427)

`planning.grid_loads.demand_types`: which demand types the run's series have, so that the grid never adds two. Null for
a run loaded before this: the next query of a plan on it asks for its load again, which sends nothing and records them.

Revision ID: 3f9c1d7a5e28
Revises: 8d3f6b2e9a71
Create Date: 2026-12-25 01:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "3f9c1d7a5e28"
down_revision: str | Sequence[str] | None = "8d3f6b2e9a71"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE planning.grid_loads
            ADD COLUMN demand_types text[]
                CHECK (demand_types <@ ARRAY['order', 'shipment', 'invoice', 'pos']),
            ADD CONSTRAINT grid_loads_demand_types_of_a_run CHECK (kind = 'run' OR demand_types IS NULL)
        """
    )
    op.execute("GRANT UPDATE (demand_types) ON planning.grid_loads TO worker_rt")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (demand_types) ON planning.grid_loads FROM worker_rt")
    op.execute(
        "ALTER TABLE planning.grid_loads DROP CONSTRAINT grid_loads_demand_types_of_a_run, DROP COLUMN demand_types"
    )
