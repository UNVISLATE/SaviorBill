"""correct unproven email verification backfill

Revision ID: 0010_email_verification_backfill_fix
Revises: 0009_admin_operations
Create Date: 2026-12-12 10:00:00.000000
"""

from alembic import op


revision = "0010_email_verification_backfill_fix"
down_revision = "0009_admin_operations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0005 помечал verified все не-guest/banned email, у которых verified_at
    # совпадает с created_at. Это не доказательство владения; снимаем отметку.
    op.execute(
        """
        UPDATE accounts a
        SET email_verified_at = NULL
        WHERE a.email_verified_at IS NOT NULL
          AND a.email_verified_at = a.created_at
          AND EXISTS (
              SELECT 1
              FROM account_email_history h
              WHERE h.account_id = a.id
                AND h.source = 'backfill'
                AND h.verified_at = a.email_verified_at
          );
        """
    )
    op.execute(
        """
        UPDATE account_email_history h
        SET verified_at = NULL,
            is_initial_verified = false
        WHERE h.source = 'backfill'
          AND NOT EXISTS (
              SELECT 1
              FROM accounts a
              WHERE a.id = h.account_id
                AND a.email_verified_at = h.verified_at
          );
        """
    )


def downgrade() -> None:
    # Не восстанавливаем неподтверждённые email: это ослабило бы безопасность.
    pass
