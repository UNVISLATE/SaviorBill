"""add soft reservations to digital keys

Revision ID: 0008_key_reservations
Revises: 0007_service_lifecycle_fields
Create Date: 2026-12-12 09:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "0008_key_reservations"
down_revision = "0007_service_lifecycle_fields"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "digi_keys",
        sa.Column("reserved_order_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "digi_keys",
        sa.Column("reserved_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_digi_keys_reserved",
        "digi_keys",
        ["service_id", "reserved_order_id"],
        unique=False,
        postgresql_where=sa.text(
            "is_used IS FALSE AND reserved_order_id IS NOT NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_digi_keys_reserved", table_name="digi_keys")
    op.drop_column("digi_keys", "reserved_until")
    op.drop_column("digi_keys", "reserved_order_id")
