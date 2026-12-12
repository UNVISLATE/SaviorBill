"""persist order params for deferred delivery

Revision ID: 0011_order_params
Revises: 0010_email_verify_fix
Create Date: 2026-12-12 10:20:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "0011_order_params"
down_revision = "0010_email_verify_fix"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_services",
        sa.Column("order_params", sa.JSON(), server_default="{}", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("user_services", "order_params")
