"""track admin task handled action

Revision ID: 0017_admin_task_handled
Revises: 0016_operations_perms
Create Date: 2026-12-13 04:15:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0017_admin_task_handled"
down_revision = "0016_operations_perms"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "admin_tasks",
        sa.Column("handled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "admin_tasks",
        sa.Column(
            "handled_by",
            sa.Integer(),
            sa.ForeignKey("accounts.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "admin_tasks",
        sa.Column("handled_action", sa.String(length=32), nullable=True),
    )
    op.create_index(
        "ix_admin_tasks_handled_at", "admin_tasks", ["handled_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_admin_tasks_handled_at", table_name="admin_tasks")
    op.drop_column("admin_tasks", "handled_action")
    op.drop_column("admin_tasks", "handled_by")
    op.drop_column("admin_tasks", "handled_at")
