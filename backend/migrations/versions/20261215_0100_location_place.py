"""catalog: the state and the municipality of a location, for its holidays (04-forecasting-engine §5.1; #98).

Two optional columns of the `locations` contract, version 1, on the entity table and its history. Expand only:
existing rows have neither, and code that does not know them leaves them null. The checks repeat the contract's,
so a value a load did not validate cannot be stored.

Revision ID: 5e1c7a9b3d20
Revises: c3a9d5e7f214
Create Date: 2026-12-15 01:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "5e1c7a9b3d20"
down_revision: str | Sequence[str] | None = "c3a9d5e7f214"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = (
    "AC", "AL", "AM", "AP", "BA", "CE", "DF", "ES", "GO", "MA", "MG", "MS", "MT", "PA",
    "PB", "PE", "PI", "PR", "RJ", "RN", "RO", "RR", "RS", "SC", "SE", "SP", "TO",
)  # fmt: skip


def upgrade() -> None:
    states = ", ".join(f"'{state}'" for state in STATES)
    for table in ("locations", "locations_history"):
        op.execute(
            f"""
            ALTER TABLE catalog.{table}
                ADD COLUMN state text CHECK (state IN ({states})),
                ADD COLUMN municipality_code text CHECK (municipality_code ~ '^[1-5][0-9]{{6}}$')
            """
        )


def downgrade() -> None:
    for table in ("locations", "locations_history"):
        op.execute(f"ALTER TABLE catalog.{table} DROP COLUMN municipality_code, DROP COLUMN state")
