"""drop archived service action snapshots

Revision ID: 0015_legacy_drop
Revises: 0014_legacy_backfill
Create Date: 2026-12-12 17:10:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "0015_legacy_drop"
down_revision = "0014_legacy_backfill"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("user_services", "actions")
    op.drop_column("services", "actions")


def downgrade() -> None:
    # Структура восстанавливается, но архивные значения обратно не переносятся:
    # runtime после миграции живёт только по actions Lua-скрипта.
    op.add_column(
        "services",
        sa.Column("actions", sa.JSON(), server_default="[]", nullable=False),
    )
    op.add_column(
        "user_services",
        sa.Column("actions", sa.JSON(), server_default="[]", nullable=False),
    )
