"""forecasting: an export may be a Parquet file (#36).

`forecasting.exports.format` accepts `parquet` next to `csv` and `xlsx`. Widening a CHECK only: the code before
this revision never writes the new value. A downgrade restores the old CHECK, and fails while a Parquet export is
recorded (an export expires in 7 days).

Revision ID: 8f2d6b4a1c93
Revises: c4e8a1f6b392
Create Date: 2026-12-19 09:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "8f2d6b4a1c93"
down_revision: str | Sequence[str] | None = "c4e8a1f6b392"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _formats(*formats: str) -> None:
    allowed = ", ".join(f"'{name}'" for name in formats)
    op.execute(
        f"""
        ALTER TABLE forecasting.exports
            DROP CONSTRAINT exports_format_check,
            ADD CONSTRAINT exports_format_check CHECK (format IN ({allowed}))
        """
    )


def upgrade() -> None:
    _formats("csv", "xlsx", "parquet")


def downgrade() -> None:
    _formats("csv", "xlsx")
