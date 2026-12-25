"""Store unique, proved native perpetual builder cashflows.

Revision ID: 47b63d18ac90
Revises: ad27c02847ef
"""

from alembic import op
import sqlalchemy as sa

revision = "47b63d18ac90"
down_revision = "ad27c02847ef"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "native_perp_fee_receipts",
        sa.Column("payment_id", sa.String(64), primary_key=True),
        sa.Column("trade_id", sa.String(64), nullable=False),
        sa.Column(
            "report_id",
            sa.String(36),
            sa.ForeignKey("hub_telemetry_reports.id"),
            nullable=False,
        ),
        sa.Column("venue", sa.String(15), nullable=False),
        sa.Column("network", sa.String(12), nullable=False),
        sa.Column("asset", sa.String(70), nullable=False),
        sa.Column("amount_usdc", sa.Numeric(36, 18), nullable=False),
        sa.Column("amount_usdt_equiv", sa.Numeric(36, 18), nullable=False),
        sa.Column("fx_provenance", sa.String(200), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("trade_id", name="uq_native_perp_fee_receipts_trade"),
        sa.CheckConstraint(
            "network = 'mainnet'", name="ck_native_perp_fee_receipts_mainnet"
        ),
        sa.CheckConstraint(
            "amount_usdc > 0 AND amount_usdt_equiv > 0",
            name="ck_native_perp_fee_receipts_positive",
        ),
    )
    op.create_index(
        "ix_native_perp_fee_receipts_report", "native_perp_fee_receipts", ["report_id"]
    )


def downgrade():
    op.drop_index(
        "ix_native_perp_fee_receipts_report", table_name="native_perp_fee_receipts"
    )
    op.drop_table("native_perp_fee_receipts")
