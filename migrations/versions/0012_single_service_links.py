"""single payment/key link with foreign keys

Revision ID: 0012_single_service_links
Revises: 0011_order_params
Create Date: 2026-12-12 10:40:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "0012_single_service_links"
down_revision = "0011_order_params"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE payments p
        SET user_svc_id = s.id
        FROM user_services s
        WHERE p.user_svc_id IS NULL
          AND s.payment_id = p.id;
        """
    )
    op.execute(
        """
        UPDATE payments p
        SET user_svc_id = NULL
        WHERE p.user_svc_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM user_services s WHERE s.id = p.user_svc_id
          );
        """
    )
    op.execute(
        """
        UPDATE digi_keys k
        SET order_id = NULL
        WHERE k.order_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM user_services s WHERE s.id = k.order_id
          );
        """
    )
    op.create_foreign_key(
        "fk_payments_user_svc",
        "payments",
        "user_services",
        ["user_svc_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_digi_keys_order",
        "digi_keys",
        "user_services",
        ["order_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_column("user_services", "payment_id")
    op.drop_column("user_services", "digikey_id")


def downgrade() -> None:
    op.add_column(
        "user_services",
        sa.Column("payment_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "user_services",
        sa.Column("digikey_id", sa.Integer(), nullable=True),
    )
    op.execute(
        """
        UPDATE user_services s
        SET payment_id = p.id
        FROM payments p
        WHERE p.user_svc_id = s.id;
        """
    )
    op.execute(
        """
        UPDATE user_services s
        SET digikey_id = k.id
        FROM digi_keys k
        WHERE k.order_id = s.id;
        """
    )
    op.drop_constraint("fk_digi_keys_order", "digi_keys", type_="foreignkey")
    op.drop_constraint("fk_payments_user_svc", "payments", type_="foreignkey")
