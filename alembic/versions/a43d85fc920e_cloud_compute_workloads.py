"""Record workload, resource class and parent on each cloud compute job."""

from alembic import op
import sqlalchemy as sa

revision = "a43d85fc920e"
down_revision = "8acb2d607c91"
branch_labels = None
depends_on = None


def upgrade():
    table = "cloud_compute_jobs"
    op.add_column(table, sa.Column("task_name", sa.String(100)))
    op.add_column(table, sa.Column("resource_class", sa.String(16)))
    op.add_column(table, sa.Column("parent_task_id", sa.String()))
    op.add_column(table, sa.Column("result_artifact", sa.String()))
    op.create_index("ix_cloud_compute_jobs_parent_task_id", table, ["parent_task_id"])


def downgrade():
    table = "cloud_compute_jobs"
    op.drop_index("ix_cloud_compute_jobs_parent_task_id", table_name=table)
    op.drop_column(table, "result_artifact")
    op.drop_column(table, "parent_task_id")
    op.drop_column(table, "resource_class")
    op.drop_column(table, "task_name")
