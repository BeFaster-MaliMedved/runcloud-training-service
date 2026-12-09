"""Initial schema: a single-row table proving the service owns and can write its database.

Revision ID: 0001
Revises:
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "schema_info",
        sa.Column("id", sa.SmallInteger(), primary_key=True),
        sa.Column("service_name", sa.String(64), nullable=False),
        sa.Column(
            "initialized_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("id = 1", name="schema_info_single_row"),
    )
    op.execute(
        sa.text("INSERT INTO schema_info (id, service_name) VALUES (1, :name)").bindparams(
            name="training-service"
        )
    )


def downgrade() -> None:
    op.drop_table("schema_info")
