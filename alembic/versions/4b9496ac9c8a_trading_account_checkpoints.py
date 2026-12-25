"""Add verified account scopes and durable runtime checkpoints."""

import sqlalchemy as sa
from alembic import op

revision = "4b9496ac9c8a"
down_revision = "31ee24f6603b"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("trading_account_owners", sa.Column("account_scope", sa.String(80)))
    op.add_column("trading_account_owners", sa.Column("checkpoint", sa.JSON()))
    op.add_column(
        "trading_account_owners", sa.Column("checkpoint_at", sa.DateTime(timezone=True))
    )
    op.create_unique_constraint(
        "uq_trading_owner_account_scope", "trading_account_owners", ["account_scope"]
    )


def downgrade():
    op.drop_constraint(
        "uq_trading_owner_account_scope", "trading_account_owners", type_="unique"
    )
    for name in ("checkpoint_at", "checkpoint", "account_scope"):
        op.drop_column("trading_account_owners", name)
