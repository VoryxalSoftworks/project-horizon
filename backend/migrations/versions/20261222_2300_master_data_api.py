"""catalog: the API writes master data (issue #81, 02-data-platform §2.5).

`api_rt` may insert and update the entities, and insert their history and hierarchy versions, in the tenant's context
(forced RLS). As for the worker: nobody deletes, and nobody changes a history row or a hierarchy version.

Revision ID: 4b8e1d6f2a97
Revises: c7b2e5a8d104
Create Date: 2026-12-22 23:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "4b8e1d6f2a97"
down_revision: str | Sequence[str] | None = "c7b2e5a8d104"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = {
    "INSERT, UPDATE": ("items", "locations", "customers", "channels"),
    "INSERT": (
        "items_history",
        "locations_history",
        "customers_history",
        "channels_history",
        "hierarchies",
        "hierarchy_versions",
        "hierarchy_levels",
        "hierarchy_nodes",
        "hierarchy_leaves",
    ),
}


def upgrade() -> None:
    for privileges, tables in GRANTS.items():
        for table in tables:
            op.execute(f"GRANT {privileges} ON catalog.{table} TO api_rt")


def downgrade() -> None:
    for privileges, tables in GRANTS.items():
        for table in tables:
            op.execute(f"REVOKE {privileges} ON catalog.{table} FROM api_rt")
