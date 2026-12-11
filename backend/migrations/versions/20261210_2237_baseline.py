"""baseline: the starting point of the schema history; it creates nothing.

Every later migration revises this one. It gives the CI round trip (upgrade, downgrade one step, upgrade) a
first step before any schema exists.

Revision ID: 525bef16b467
Revises:
Create Date: 2026-12-10 22:37:05.129732
"""

from collections.abc import Sequence

revision: str = "525bef16b467"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
