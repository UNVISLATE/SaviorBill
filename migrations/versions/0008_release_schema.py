"""post-release schema: key reservations, operations queue, links and promo reservations

Revision ID: 0008_release_schema
Revises: 0007_service_lifecycle_fields
Create Date: 2026-12-13 12:20:00.000000

Squash of 0008-0013 and 0017 for upgrades from v0.2.4/v0.2.5-rc.1.
0001-0007 are released and therefore stay untouched.
"""

from alembic import op
import sqlalchemy as sa


revision = "0008_release_schema"
down_revision = "0007_service_lifecycle_fields"
branch_labels = None
depends_on = None


def _create_admin_tasks() -> None:
    op.create_table(
        "admin_tasks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("dedup_key", sa.String(length=160), nullable=False),
        sa.Column("task_type", sa.String(length=64), nullable=False),
        sa.Column(
            "status", sa.String(length=16), server_default="open", nullable=False
        ),
        sa.Column(
            "severity",
            sa.String(length=16),
            server_default="warning",
            nullable=False,
        ),
        sa.Column("ref_type", sa.String(length=32), nullable=True),
        sa.Column("ref_id", sa.Integer(), nullable=True),
        sa.Column("payload", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("required_perm", sa.String(length=128), nullable=True),
        sa.Column("last_error", sa.String(length=512), nullable=True),
        sa.Column(
            "resolved_by",
            sa.Integer(),
            sa.ForeignKey("accounts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution", sa.String(length=64), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("handled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "handled_by",
            sa.Integer(),
            sa.ForeignKey("accounts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("handled_action", sa.String(length=32), nullable=True),
    )
    op.create_index("ix_admin_tasks_task_type", "admin_tasks", ["task_type"])
    op.create_index("ix_admin_tasks_status", "admin_tasks", ["status"])
    op.create_index(
        "uq_admin_tasks_active_dedup",
        "admin_tasks",
        ["dedup_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('open', 'in_progress')"),
    )
    op.create_index(
        "ix_admin_tasks_status_type", "admin_tasks", ["status", "task_type"]
    )


def _create_promo_reservations() -> None:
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
        sa.ForeignKeyConstraint(
            ["promocode_id"], ["promocodes.id"], ondelete="CASCADE"
        ),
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


def upgrade() -> None:
    # 0010: correct the optimistic email verification backfill from 0005.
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

    # 0008: soft key reservations.
    op.add_column(
        "digi_keys", sa.Column("reserved_order_id", sa.Integer(), nullable=True)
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

    # 0009 + 0017: operations queue with handled metadata.
    _create_admin_tasks()

    # 0011: deferred delivery params.
    op.add_column(
        "user_services",
        sa.Column("order_params", sa.JSON(), server_default="{}", nullable=False),
    )

    # 0012: one canonical payment/key link with FK constraints.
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
        SET order_id = s.id
        FROM user_services s
        WHERE k.order_id IS NULL
          AND s.digikey_id = k.id;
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

    # 0013: promo reservations for pending orders.
    _create_promo_reservations()


def downgrade() -> None:
    op.drop_index("ix_promo_reservations_expires_at", table_name="promo_reservations")
    op.drop_index("ix_promo_reservations_order_id", table_name="promo_reservations")
    op.drop_index("ix_promo_reservations_account_id", table_name="promo_reservations")
    op.drop_index(
        "ix_promo_reservations_promocode_id", table_name="promo_reservations"
    )
    op.drop_table("promo_reservations")

    op.add_column(
        "user_services", sa.Column("payment_id", sa.Integer(), nullable=True)
    )
    op.add_column(
        "user_services", sa.Column("digikey_id", sa.Integer(), nullable=True)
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

    op.drop_column("user_services", "order_params")
    op.drop_index("ix_admin_tasks_status_type", table_name="admin_tasks")
    op.drop_index("uq_admin_tasks_active_dedup", table_name="admin_tasks")
    op.drop_index("ix_admin_tasks_status", table_name="admin_tasks")
    op.drop_index("ix_admin_tasks_task_type", table_name="admin_tasks")
    op.drop_table("admin_tasks")
    op.drop_index("ix_digi_keys_reserved", table_name="digi_keys")
    op.drop_column("digi_keys", "reserved_until")
    op.drop_column("digi_keys", "reserved_order_id")
