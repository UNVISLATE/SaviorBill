"""pre-release schema: promo uniqueness, GDPR history, lifecycle, reservations, queue

Revision ID: 0004_release_schema
Revises: 0003_lua_artifacts_and_plugins
Create Date: 2026-12-13 05:30:00.000000

Pre-release squash of 0004-0013 and 0017. The removed migrations were created
between v0.2.4-rc.1 and the first post-audit release; keeping them as separate
steps made an upgrade from the release candidate needlessly long.
"""

from alembic import op
import sqlalchemy as sa


revision = "0004_release_schema"
down_revision = "0003_lua_artifacts_and_plugins"
branch_labels = None
depends_on = None


def _create_account_email_history() -> None:
    op.create_table(
        "account_email_history",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "is_initial_verified",
            sa.Boolean(),
            server_default="false",
            nullable=False,
        ),
        sa.Column(
            "source",
            sa.String(length=32),
            server_default="profile",
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_account_email_history_account_id"),
        "account_email_history",
        ["account_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_account_email_history_email"),
        "account_email_history",
        ["email"],
        unique=False,
    )
    op.create_index(
        "ix_account_email_history_acc_created",
        "account_email_history",
        ["account_id", "created_at"],
        unique=False,
    )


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
    # 0004: promo_uses uniqueness.
    op.execute(
        """
        DELETE FROM promo_uses a
        USING promo_uses b
        WHERE a.id > b.id
          AND a.promocode_id = b.promocode_id
          AND a.account_id = b.account_id;
        """
    )
    op.create_unique_constraint(
        "uq_promo_uses_code_account",
        "promo_uses",
        ["promocode_id", "account_id"],
    )
    op.execute(
        """
        UPDATE promocodes p
        SET used_count = (
            SELECT count(*) FROM promo_uses u WHERE u.promocode_id = p.id
        )
        WHERE p.used_count <> (
            SELECT count(*) FROM promo_uses u WHERE u.promocode_id = p.id
        );
        """
    )

    # 0005 + 0010: email history and a conservative verified backfill.
    op.add_column(
        "accounts",
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "accounts",
        sa.Column("last_security_change_at", sa.DateTime(timezone=True), nullable=True),
    )
    _create_account_email_history()
    op.execute(
        """
        INSERT INTO account_email_history
            (created_at, account_id, email, verified_at, is_initial_verified, source)
        SELECT a.created_at,
               a.id,
               lower(trim(a.email)),
               NULL,
               false,
               'backfill'
        FROM accounts a
        WHERE a.email IS NOT NULL AND trim(a.email) <> '';
        """
    )

    # 0006: query indexes.
    op.create_index(op.f("ix_settings_prefix"), "settings", ["prefix"], unique=False)
    op.create_index(
        "ix_digi_keys_service_unused",
        "digi_keys",
        ["service_id", "id"],
        unique=False,
        postgresql_where=sa.text("is_used IS FALSE"),
    )

    # 0007: lifecycle and auto-renew fields.
    op.add_column(
        "user_services", sa.Column("pending_order_config", sa.JSON(), nullable=True)
    )
    op.add_column(
        "user_services",
        sa.Column("pending_apply_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "user_services",
        sa.Column("auto_renew", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column(
        "user_services",
        sa.Column(
            "auto_renew_attempts", sa.Integer(), server_default="0", nullable=False
        ),
    )
    op.add_column(
        "user_services",
        sa.Column("auto_renew_last_error", sa.String(length=256), nullable=True),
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
    op.drop_column("user_services", "auto_renew_last_error")
    op.drop_column("user_services", "auto_renew_attempts")
    op.drop_column("user_services", "auto_renew")
    op.drop_column("user_services", "pending_apply_at")
    op.drop_column("user_services", "pending_order_config")
    op.drop_index("ix_digi_keys_service_unused", table_name="digi_keys")
    op.drop_index(op.f("ix_settings_prefix"), table_name="settings")
    op.drop_index("ix_account_email_history_acc_created", table_name="account_email_history")
    op.drop_index(
        op.f("ix_account_email_history_email"), table_name="account_email_history"
    )
    op.drop_index(
        op.f("ix_account_email_history_account_id"), table_name="account_email_history"
    )
    op.drop_table("account_email_history")
    op.drop_column("accounts", "last_security_change_at")
    op.drop_column("accounts", "email_verified_at")
    op.drop_constraint(
        "uq_promo_uses_code_account", "promo_uses", type_="unique"
    )
