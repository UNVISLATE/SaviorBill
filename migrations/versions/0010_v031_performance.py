"""v0.3.1 performance: idempotency, task archive event ids and delivery indexes

Revision ID: 0010_v031_performance
Revises: 0009_legacy_cleanup
Create Date: 2026-12-14 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "0010_v031_performance"
down_revision = "0009_legacy_cleanup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "idempotency_keys",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("scope", sa.String(length=32), nullable=False),
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("response_order_id", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["response_order_id"], ["user_services.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "scope", "key", name="uq_idempotency_keys_account_scope_key"
        ),
    )
    op.create_index(
        "ix_idempotency_keys_expires_at",
        "idempotency_keys",
        ["expires_at"],
        unique=False,
    )

    op.add_column(
        "task_archive", sa.Column("event_id", sa.String(length=64), nullable=True)
    )
    op.create_index(
        "uq_task_archive_event_id",
        "task_archive",
        ["event_id"],
        unique=True,
    )

    op.create_index(
        "ix_auth_sessions_active",
        "auth_sessions",
        ["account_id", "expires_at"],
        unique=False,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index(
        "ix_scheduled_tasks_processing_lease",
        "scheduled_tasks",
        ["locked_until"],
        unique=False,
        postgresql_where=sa.text("status = 'processing'"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_scheduled_tasks_processing_lease", table_name="scheduled_tasks"
    )
    op.drop_index("ix_auth_sessions_active", table_name="auth_sessions")
    op.drop_index("uq_task_archive_event_id", table_name="task_archive")
    op.drop_column("task_archive", "event_id")
    op.drop_index("ix_idempotency_keys_expires_at", table_name="idempotency_keys")
    op.drop_table("idempotency_keys")
