"""admin operations task queue

Revision ID: 0009_admin_operations
Revises: 0008_key_reservations
Create Date: 2026-12-12 09:30:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "0009_admin_operations"
down_revision = "0008_key_reservations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_tasks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("dedup_key", sa.String(length=160), nullable=False),
        sa.Column("task_type", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="open", nullable=False),
        sa.Column("severity", sa.String(length=16), server_default="warning", nullable=False),
        sa.Column("ref_type", sa.String(length=32), nullable=True),
        sa.Column("ref_id", sa.Integer(), nullable=True),
        sa.Column("payload", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("required_perm", sa.String(length=128), nullable=True),
        sa.Column("last_error", sa.String(length=512), nullable=True),
        sa.Column("resolved_by", sa.Integer(), sa.ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution", sa.String(length=64), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
    )
    op.create_index("ix_admin_tasks_task_type", "admin_tasks", ["task_type"])
    op.create_index("ix_admin_tasks_status", "admin_tasks", ["status"])
    op.create_index(
        "uq_admin_tasks_active_dedup",
        "admin_tasks",
        ["dedup_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('open', 'in_progress')"),
    )
    op.create_index(
        "ix_admin_tasks_status_type", "admin_tasks", ["status", "task_type"]
    )


def downgrade() -> None:
    op.drop_index("ix_admin_tasks_status_type", table_name="admin_tasks")
    op.drop_index("uq_admin_tasks_active_dedup", table_name="admin_tasks")
    op.drop_index("ix_admin_tasks_status", table_name="admin_tasks")
    op.drop_index("ix_admin_tasks_task_type", table_name="admin_tasks")
    op.drop_table("admin_tasks")
