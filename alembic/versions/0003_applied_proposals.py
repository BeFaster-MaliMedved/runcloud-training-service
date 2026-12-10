"""Milestone 5: applied AI Coach proposals (idempotent application per proposal id).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "applied_proposals",
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("base_version", sa.Integer(), nullable=False),
        sa.Column("applied_version", sa.Integer(), nullable=False),
        sa.Column(
            "applied_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("proposal_id", name=op.f("pk_applied_proposals")),
    )
    op.create_index(
        op.f("ix_applied_proposals_user_key"), "applied_proposals", ["user_key"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_applied_proposals_user_key"), table_name="applied_proposals")
    op.drop_table("applied_proposals")
