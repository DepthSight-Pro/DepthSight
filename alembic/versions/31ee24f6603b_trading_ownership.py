"""Durable ownership and unresolved exchange writes for testnet trading workers."""

import sqlalchemy as sa
from alembic import op

revision = "31ee24f6603b"
down_revision = "a43d85fc920e"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "trading_account_owners",
        sa.Column("api_key_id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("worker", sa.String(64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("token", sa.String(32)),
        sa.Column("requested_worker", sa.String(64)),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_trading_account_owners_worker", "trading_account_owners", ["worker"]
    )
    op.create_table(
        "trading_order_writes",
        sa.Column("api_key_id", sa.Integer(), primary_key=True),
        sa.Column("operation_id", sa.String(96), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("exchange_order_ref", sa.String(64)),
        sa.Column("client_order_ref", sa.String(64)),
        sa.Column("is_algo", sa.Boolean(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_trading_order_unresolved",
        "trading_order_writes",
        ["api_key_id"],
        postgresql_where=sa.text("resolved_at IS NULL"),
    )

    op.create_table(
        "trading_fleet_instances",
        sa.Column("request_id", sa.String(32), primary_key=True),
        sa.Column("provider_config", sa.String(256), nullable=False),
        sa.Column("reference", sa.String(64), unique=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("rate_microusd_hour", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_action_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
    )


def downgrade():
    # The journal is required to prove whether a previous process can still trade.
    accounts = (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM trading_account_owners LIMIT 1"))
        .first()
    )
    instances = (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM trading_fleet_instances LIMIT 1"))
        .first()
    )
    if accounts or instances:
        raise RuntimeError("Keep the trading journal until the fleet has been retired")
    op.drop_table("trading_fleet_instances")
    op.drop_table("trading_order_writes")
    op.drop_table("trading_account_owners")
