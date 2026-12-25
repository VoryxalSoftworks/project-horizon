"""catalog: how each item is replenished at each location, loaded from a file (01-domain-model §2.1; #454).

`catalog.item_locations` holds every version. A tenant table under forced RLS. The worker inserts and reads, and nobody
updates or deletes: a load adds a version of what changed and an inactive one of what its file left out, all with one
`valid_from`. A forecast run uses, for each item-location, the last version from before it was registered. No route
reads the table, so the API has no grant on it.

Revision ID: 7c1e9a5d3f46
Revises: 5d0f8b2e7a13
Create Date: 2026-12-25 21:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "7c1e9a5d3f46"
down_revision: str | Sequence[str] | None = "5d0f8b2e7a13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalog.item_locations (
            tenant_id uuid NOT NULL,
            item_code text NOT NULL,
            location_code text NOT NULL,
            valid_from timestamptz NOT NULL,
            lead_time_days double precision CHECK (lead_time_days BETWEEN 0 AND 3650),
            lead_time_deviation_days double precision CHECK (lead_time_deviation_days BETWEEN 0 AND 3650),
            review_days double precision CHECK (review_days BETWEEN 0 AND 3650),
            active boolean NOT NULL,
            batch_id uuid NOT NULL,
            PRIMARY KEY (tenant_id, item_code, location_code, valid_from)
        )
        """
    )
    for statement in tenant_isolation_statements("item_locations", schema="catalog"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT ON catalog.item_locations TO worker_rt")


def downgrade() -> None:
    op.execute("DROP TABLE catalog.item_locations")
