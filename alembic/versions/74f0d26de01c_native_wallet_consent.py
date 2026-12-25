"""Store ephemeral native wallet consent and encrypted wallet-specific delegates.

Revision ID: 74f0d26de01c
Revises: 47b63d18ac90
"""

import sqlalchemy as sa
from alembic import op

revision = "74f0d26de01c"
down_revision = "47b63d18ac90"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "native_wallet_sessions",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("state", sa.String(28), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("record", sa.JSON(), nullable=False),
    )
    op.create_index(
        "ix_native_wallet_sessions_user",
        "native_wallet_sessions",
        ["user_id", "expires_at"],
    )
    op.create_table(
        "native_wallet_bindings",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("venue", sa.String(12), nullable=False),
        sa.Column("network", sa.String(10), nullable=False),
        sa.Column("chain_id", sa.Integer(), nullable=False),
        sa.Column("owner", sa.String(66), nullable=False),
        sa.Column("account", sa.String(66), nullable=False),
        sa.Column("delegate", sa.String(66), nullable=False),
        sa.Column("sealed_key", sa.Text(), nullable=False),
        sa.Column("builder", sa.String(66)),
        sa.Column("fee_units", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.UniqueConstraint(
            "venue",
            "network",
            "chain_id",
            "account",
            name="uq_native_wallet_binding_scope",
        ),
    )
    op.create_index(
        "ix_native_wallet_bindings_user", "native_wallet_bindings", ["user_id"]
    )


def downgrade():
    op.drop_table("native_wallet_bindings")
    op.drop_table("native_wallet_sessions")
