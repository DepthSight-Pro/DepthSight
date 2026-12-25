"""Persist the optional cloud compute queue and reservations."""

from alembic import op
import sqlalchemy as sa

revision = "8acb2d607c91"
down_revision = "e1b2c3d4f5a6"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "cloud_compute_jobs",
        sa.Column("task_id", sa.String(), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("request", sa.JSON(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("queue_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True)),
        sa.Column("launch_config", sa.JSON()),
        sa.Column("task_arn", sa.String()),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("reserved_microusd", sa.Integer(), nullable=False),
        sa.Column("spent_microusd", sa.Integer(), nullable=False),
        sa.Column("rate_microusd_hour", sa.Integer(), nullable=False),
        sa.Column("execution_seconds", sa.Integer(), nullable=False),
        sa.Column("stopped_at", sa.DateTime(timezone=True)),
        sa.Column("observed_seconds", sa.Integer()),
    )
    for column in ("state", "stopped_at", "user_id"):
        op.create_index(
            f"ix_cloud_compute_jobs_{column}", "cloud_compute_jobs", [column]
        )


def downgrade():
    op.drop_table("cloud_compute_jobs")
