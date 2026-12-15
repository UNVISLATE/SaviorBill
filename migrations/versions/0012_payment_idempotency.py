"""v0.4.0 payment create idempotency response link

Revision ID: 0012_payment_idem
Revises: 0011_operations
Create Date: 2026-12-16 00:10:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "0012_payment_idem"
down_revision = "0011_operations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "idempotency_keys",
        sa.Column("response_payment_id", sa.BigInteger(), nullable=True),
    )
    op.create_foreign_key(
        "fk_idempotency_keys_response_payment_id",
        "idempotency_keys",
        "payments",
        ["response_payment_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_idempotency_keys_response_payment_id",
        "idempotency_keys",
        type_="foreignkey",
    )
    op.drop_column("idempotency_keys", "response_payment_id")
