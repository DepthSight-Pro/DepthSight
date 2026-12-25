"""Store operator limits for cloud resource admission."""

from alembic import op
import sqlalchemy as sa

revision = "70987c3a2e41"
down_revision = "4b9496ac9c8a"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "cloud_budget_policy",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("global_microusd", sa.BigInteger(), nullable=False),
        sa.Column("research_microusd", sa.BigInteger(), nullable=False),
        sa.Column("trading_reserve_microusd", sa.BigInteger(), nullable=False),
        sa.Column(
            "updated_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_cloud_budget_policy_singleton"),
    )


def downgrade():
    op.drop_table("cloud_budget_policy")
