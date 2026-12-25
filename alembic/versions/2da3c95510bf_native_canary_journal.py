"""One-time supervised native testnet canary journal."""

import sqlalchemy as sa
from alembic import op

revision = "2da3c95510bf"
down_revision = "8ab57cf624e1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "native_testnet_canary_attempts",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("worker", sa.String(64), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("deadline_ms", sa.BigInteger(), nullable=False),
        sa.Column("touched_at_ms", sa.BigInteger(), nullable=False),
        sa.Column("plan", sa.JSON(), nullable=False),
        sa.Column("events", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("native_testnet_canary_attempts")
