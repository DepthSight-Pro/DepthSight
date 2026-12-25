"""Keep native Testnet recovery checkpoints separate from trading history.

Revision ID: d18a6c39e2b7
Revises: 2da3c95510bf
"""

import sqlalchemy as sa
from alembic import op

revision = "d18a6c39e2b7"
down_revision = "2da3c95510bf"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "native_testnet_recovery_records",
        sa.Column("api_key_id", sa.Integer(), primary_key=True),
        sa.Column("generation", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("account_scope", sa.String(80), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checkpoint", sa.JSON(), nullable=True),
        sa.Column("proof", sa.JSON(), nullable=False),
        sa.Column("exit_status", sa.String(24), nullable=False),
    )


def downgrade():
    records = sa.table("native_testnet_recovery_records")
    if (
        op.get_bind()
        .execute(sa.select(sa.literal(1)).select_from(records).limit(1))
        .scalar()
    ):
        raise RuntimeError(
            "Preserve native Testnet recovery records before downgrading."
        )
    op.drop_table("native_testnet_recovery_records")
