"""catalog: placeholders for the codes fact batches name and master data lacks (02-data-platform §2.2; #246).

`placeholder` marks an item, location, customer or channel that a committed fact batch named while the tenant's
master data did not have it, and unknown codes were a warning. A master data load of the code replaces its values
and clears the mark. The history tables carry the mark too, so a version says whether it was a placeholder. Every
existing row is a loaded entity: the default is false.

Revision ID: 7d41b9e2c5a3
Revises: 55a66d58f770
Create Date: 2026-12-13 04:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "7d41b9e2c5a3"
down_revision: str | Sequence[str] | None = "55a66d58f770"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ENTITIES = ("items", "locations", "customers", "channels")


def upgrade() -> None:
    for entity in ENTITIES:
        for table in (entity, f"{entity}_history"):
            op.execute(f"ALTER TABLE catalog.{table} ADD COLUMN placeholder boolean NOT NULL DEFAULT false")


def downgrade() -> None:
    for entity in ENTITIES:
        for table in (entity, f"{entity}_history"):
            op.execute(f"ALTER TABLE catalog.{table} DROP COLUMN placeholder")
