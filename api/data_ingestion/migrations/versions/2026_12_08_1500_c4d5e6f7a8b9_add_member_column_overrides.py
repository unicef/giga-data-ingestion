"""Member schemas can override imported core columns.

Revision ID: c4d5e6f7a8b9
Revises: f3a4b5c6d7e8
Create Date: 2026-12-08 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c4d5e6f7a8b9"
down_revision: str | None = "f3a4b5c6d7e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "schema_version_columns",
        sa.Column(
            "column_kind",
            sa.VARCHAR(length=20),
            nullable=False,
            server_default="owned",
        ),
    )
    op.add_column(
        "schema_version_columns",
        sa.Column("store_on_member_table", sa.Boolean(), nullable=True),
    )
    op.add_column(
        "schema_version_columns",
        sa.Column(
            "overridden_fields",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("schema_version_columns", "overridden_fields")
    op.drop_column("schema_version_columns", "store_on_member_table")
    op.drop_column("schema_version_columns", "column_kind")
