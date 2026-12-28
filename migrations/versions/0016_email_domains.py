"""Email domain block/allow lists (blacklist/whitelist mode).

Revision ID: 0016_email_domains
Revises: 0015_lua_diagnostics
Create Date: 2026-12-22 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0016_email_domains"
down_revision = "0015_lua_diagnostics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "email_domains",
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column(
            "kind",
            sa.String(length=16),
            server_default="blocked",
            nullable=False,
        ),
        sa.Column("reason", sa.String(length=255), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("domain", "kind"),
    )
    op.execute(
        """
        INSERT INTO email_domains (domain, kind, reason, created_at)
        SELECT domain, 'blocked', reason, created_at
        FROM banned_email_domains
        """
    )
    op.drop_table("banned_email_domains")


def downgrade() -> None:
    op.create_table(
        "banned_email_domains",
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column("reason", sa.String(length=255), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("domain"),
    )
    op.execute(
        """
        INSERT INTO banned_email_domains (domain, reason, created_at)
        SELECT domain, reason, created_at
        FROM email_domains
        WHERE kind = 'blocked'
        """
    )
    op.drop_table("email_domains")
