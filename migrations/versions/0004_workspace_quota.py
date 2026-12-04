"""Add persistent ext4 workspace project IDs and cleanup records."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

project_ids = sa.Sequence("workspace_project_id_seq", maxvalue=2_147_483_647, cycle=False)


def upgrade() -> None:
    op.execute(sa.schema.CreateSequence(project_ids))
    op.create_table(
        "workspace_allocations",
        sa.Column("workspace_key", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.Integer(), nullable=False, unique=True),
        sa.Column("owner_task_id", sa.Uuid()),
        sa.Column("owner_started_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_table("workspace_allocations")
    op.execute(sa.schema.DropSequence(project_ids))
