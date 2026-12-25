"""Durable one-shot RISEx testnet owner approval audit.

Revision ID: 8ab57cf624e1
Revises: 51ef0fe01c28
"""

from alembic import op
import sqlalchemy as sa

revision = "8ab57cf624e1"
down_revision = "51ef0fe01c28"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "native_risex_operator_approvals",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "binding_id",
            sa.String(32),
            sa.ForeignKey("native_wallet_bindings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("owner", sa.String(42), nullable=False),
        sa.Column("delegate", sa.String(42), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("intent", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("sign_by", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("submitted_at", sa.Integer()),
        sa.Column("min_observed_at", sa.Integer()),
        sa.Column("verified_at", sa.Integer()),
        sa.Column("proof_block", sa.String(66)),
    )
    op.create_index(
        "ix_native_risex_approvals_scope",
        "native_risex_operator_approvals",
        ["user_id", "binding_id", "state", "expires_at"],
    )


def downgrade():
    op.drop_index(
        "ix_native_risex_approvals_scope", table_name="native_risex_operator_approvals"
    )
    op.drop_table("native_risex_operator_approvals")
