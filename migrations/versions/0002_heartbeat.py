"""Add the task heartbeat and its recovery index."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_tasks_status_heartbeat", "tasks", ["status", "heartbeat_at"])


def downgrade() -> None:
    op.drop_index("ix_tasks_status_heartbeat", table_name="tasks")
    op.drop_column("tasks", "heartbeat_at")
