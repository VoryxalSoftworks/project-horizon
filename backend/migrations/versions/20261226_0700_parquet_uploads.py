"""Parquet uploads (issue #317, 02-data-platform §2.3): `ingestion.uploads.file_format` may be `parquet`.

A downgrade is refused while an upload is a Parquet file.

Revision ID: 7d3a5c81be24
Revises: e2b7f4a91c60
Create Date: 2026-12-26 07:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "7d3a5c81be24"
down_revision: str | Sequence[str] | None = "e2b7f4a91c60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECK = "uploads_file_format_check"


def _allow(formats: str) -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        f"ALTER TABLE ingestion.uploads DROP CONSTRAINT {CHECK}, "
        f"ADD CONSTRAINT {CHECK} CHECK (file_format IN ({formats}))"
    )


def upgrade() -> None:
    _allow("'csv', 'xlsx', 'parquet'")


def downgrade() -> None:
    _allow("'csv', 'xlsx'")
