"""tiered key delivery pools on digi_keys

Revision ID: 0014_key_pools
Revises: 0013_storefront_slugs
Create Date: 2026-12-19 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0014_key_pools"
down_revision = "0013_storefront_slugs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing rows belong to fixed-price services and receive the default pool.
    # Tiered key pools must be imported after this migration (legacy tiered key
    # services are rejected by validation).
    op.add_column(
        "digi_keys",
        sa.Column("pool_key", sa.Text(), server_default="", nullable=False),
    )
    op.drop_index("ix_digi_keys_service_unused", table_name="digi_keys")
    op.drop_index("ix_digi_keys_reserved", table_name="digi_keys")
    op.create_index(
        "ix_digi_keys_service_pool_unused",
        "digi_keys",
        ["service_id", "pool_key", "id"],
        unique=False,
        postgresql_where=sa.text("is_used IS FALSE"),
    )
    op.create_index(
        "ix_digi_keys_service_pool_reserved",
        "digi_keys",
        ["service_id", "pool_key", "reserved_order_id"],
        unique=False,
        postgresql_where=sa.text(
            "is_used IS FALSE AND reserved_order_id IS NOT NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_digi_keys_service_pool_reserved", table_name="digi_keys")
    op.drop_index("ix_digi_keys_service_pool_unused", table_name="digi_keys")
    op.create_index(
        "ix_digi_keys_service_unused",
        "digi_keys",
        ["service_id", "id"],
        unique=False,
        postgresql_where=sa.text("is_used IS FALSE"),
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
    op.drop_column("digi_keys", "pool_key")
