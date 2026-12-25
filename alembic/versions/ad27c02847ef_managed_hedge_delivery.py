"""Keep managed cross-exchange close intent through worker handoff."""

from alembic import op
import sqlalchemy as sa

revision = "ad27c02847ef"
down_revision = "70987c3a2e41"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("trading_account_owners", sa.Column("runtime_scope", sa.String(64)))
    op.create_table(
        "trading_hedge_legs",
        sa.Column("user_id", sa.Integer(), primary_key=True),
        sa.Column("key_id", sa.Integer(), primary_key=True),
        sa.Column("entry_id", sa.String(96), primary_key=True),
        sa.Column("group_ref", sa.String(64), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("entered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("quantity", sa.Numeric(38, 18), nullable=False),
    )
    op.create_index(
        "ix_trading_hedge_legs_group",
        "trading_hedge_legs",
        ["user_id", "key_id", "group_ref", "symbol", "entered_at"],
    )
    op.create_table(
        "trading_hedge_closes",
        sa.Column("user_id", sa.Integer(), primary_key=True),
        sa.Column("request_id", sa.String(32), primary_key=True),
        sa.Column("target_key_id", sa.Integer(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_trading_hedge_pending_target",
        "trading_hedge_closes",
        ["user_id", "target_key_id"],
        postgresql_where=sa.text("acknowledged_at IS NULL"),
    )


def downgrade():
    op.drop_table("trading_hedge_closes")
    op.drop_table("trading_hedge_legs")
    op.drop_column("trading_account_owners", "runtime_scope")
