"""lua diagnostics metadata

Revision ID: 0015_lua_diagnostics
Revises: 0014_key_pools
Create Date: 2026-12-20 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0015_lua_diagnostics"
down_revision = "0014_key_pools"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "lua_diagnostics",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("script_id", sa.Integer(), nullable=True),
        sa.Column("script_version", sa.Integer(), nullable=True),
        sa.Column("script_sha256", sa.String(length=64), nullable=True),
        sa.Column("cid", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("file_path", sa.String(length=512), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("peak_memory_kb", sa.Integer(), nullable=True),
        sa.Column("meta", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(
            ["script_id"], ["lua_scripts.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_lua_diagnostics_created_at", "lua_diagnostics", ["created_at"], unique=False
    )
    op.create_index(
        "ix_lua_diagnostics_script_id", "lua_diagnostics", ["script_id"], unique=False
    )
    op.create_index(
        "ix_lua_diagnostics_cid", "lua_diagnostics", ["cid"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_lua_diagnostics_cid", table_name="lua_diagnostics")
    op.drop_index("ix_lua_diagnostics_script_id", table_name="lua_diagnostics")
    op.drop_index("ix_lua_diagnostics_created_at", table_name="lua_diagnostics")
    op.drop_table("lua_diagnostics")
