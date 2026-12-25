"""Point a native testnet wallet binding at an optional inactive worker key.

Revision ID: 51ef0fe01c28
Revises: 74f0d26de01c
"""

from alembic import op
import sqlalchemy as sa

revision = "51ef0fe01c28"
down_revision = "74f0d26de01c"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("native_wallet_bindings") as batch:
        batch.add_column(sa.Column("runtime_key_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_native_wallet_runtime_key",
            "api_keys",
            ["runtime_key_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_unique_constraint(
            "uq_native_wallet_runtime_key", ["runtime_key_id"]
        )


def downgrade():
    with op.batch_alter_table("native_wallet_bindings") as batch:
        batch.drop_constraint("uq_native_wallet_runtime_key", type_="unique")
        batch.drop_constraint("fk_native_wallet_runtime_key", type_="foreignkey")
        batch.drop_column("runtime_key_id")
