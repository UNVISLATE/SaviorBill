"""v0.4.0 async operations: durable operation records and idempotency indexes

Revision ID: 0011_operations
Revises: 0010_v031_performance
Create Date: 2026-12-16 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0011_operations"
down_revision = "0010_v031_performance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "operations",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.BigInteger(), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=True),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("target_type", sa.String(length=32), nullable=False),
        sa.Column("target_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "request_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "result_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("request_hash", sa.String(length=128), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["account_id"], ["accounts.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_operations_account_status",
        "operations",
        ["account_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_operations_target",
        "operations",
        ["target_type", "target_id"],
        unique=False,
    )
    op.create_index(
        "ix_operations_status_created",
        "operations",
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "uq_operations_active_target",
        "operations",
        ["target_type", "target_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('pending', 'processing') AND target_id IS NOT NULL"
        ),
    )
    op.create_index(
        "uq_operations_account_kind_idem",
        "operations",
        ["account_id", "kind", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_operations_account_kind_idem", table_name="operations")
    op.drop_index("uq_operations_active_target", table_name="operations")
    op.drop_index("ix_operations_status_created", table_name="operations")
    op.drop_index("ix_operations_target", table_name="operations")
    op.drop_index("ix_operations_account_status", table_name="operations")
    op.drop_table("operations")
