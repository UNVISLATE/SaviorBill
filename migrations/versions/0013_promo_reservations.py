"""add promo reservations for pending orders

Revision ID: 0013_promo_reservations
Revises: 0012_single_service_links
Create Date: 2026-12-12 16:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "0013_promo_reservations"
down_revision = "0012_single_service_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "promo_reservations",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("promocode_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["promocode_id"], ["promocodes.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["order_id"], ["user_services.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "promocode_id", "account_id", name="uq_promo_reservations_code_account"
        ),
    )
    op.create_index(
        "ix_promo_reservations_promocode_id",
        "promo_reservations",
        ["promocode_id"],
    )
    op.create_index(
        "ix_promo_reservations_account_id",
        "promo_reservations",
        ["account_id"],
    )
    op.create_index(
        "ix_promo_reservations_order_id",
        "promo_reservations",
        ["order_id"],
    )
    op.create_index(
        "ix_promo_reservations_expires_at",
        "promo_reservations",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_promo_reservations_expires_at", table_name="promo_reservations")
    op.drop_index("ix_promo_reservations_order_id", table_name="promo_reservations")
    op.drop_index("ix_promo_reservations_account_id", table_name="promo_reservations")
    op.drop_index(
        "ix_promo_reservations_promocode_id", table_name="promo_reservations"
    )
    op.drop_table("promo_reservations")
