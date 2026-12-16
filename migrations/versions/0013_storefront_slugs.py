"""global storefront slug uniqueness across catalogs and services

Revision ID: 0013_storefront_slugs
Revises: 0012_payment_idem
Create Date: 2026-12-17 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0013_storefront_slugs"
down_revision = "0012_payment_idem"
branch_labels = None
depends_on = None


_CONFLICTS_SQL = """
SELECT c.slug AS slug, c.id AS catalog_id, s.id AS service_id
FROM svc_catalogs c
JOIN services s ON s.slug = c.slug
ORDER BY c.slug
"""


def _ensure_no_slug_conflicts(bind) -> None:
    rows = bind.execute(sa.text(_CONFLICTS_SQL)).all()
    if not rows:
        return
    details = ", ".join(
        f"{row.slug} (catalog id={row.catalog_id}, service id={row.service_id})"
        for row in rows
    )
    raise RuntimeError(
        "storefront slug conflicts between svc_catalogs and services; "
        "rename one side manually before applying migration: "
        f"{details}"
    )


_TRIGGER_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION storefront_slugs_sync() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        DELETE FROM storefront_slugs
        WHERE entity_type = TG_ARGV[0] AND entity_id = OLD.id;
        RETURN OLD;
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF NEW.slug IS DISTINCT FROM OLD.slug THEN
            DELETE FROM storefront_slugs
            WHERE entity_type = TG_ARGV[0] AND entity_id = NEW.id;
            INSERT INTO storefront_slugs (slug, entity_type, entity_id)
            VALUES (NEW.slug, TG_ARGV[0], NEW.id);
        END IF;
        RETURN NEW;
    END IF;

    INSERT INTO storefront_slugs (slug, entity_type, entity_id)
    VALUES (NEW.slug, TG_ARGV[0], NEW.id);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""


def upgrade() -> None:
    op.create_table(
        "storefront_slugs",
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("entity_type", sa.String(length=16), nullable=False),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("slug", name="storefront_slugs_pkey"),
        sa.UniqueConstraint(
            "entity_type", "entity_id", name="uq_storefront_slugs_entity"
        ),
        sa.CheckConstraint(
            "entity_type IN ('catalog', 'service')",
            name="ck_storefront_slugs_entity_type",
        ),
    )

    _ensure_no_slug_conflicts(op.get_bind())

    op.execute(
        sa.text(
            "INSERT INTO storefront_slugs (slug, entity_type, entity_id) "
            "SELECT slug, 'catalog', id FROM svc_catalogs "
            "UNION ALL "
            "SELECT slug, 'service', id FROM services"
        )
    )

    op.execute(sa.text(_TRIGGER_FUNCTION_SQL))
    op.execute(
        sa.text(
            "CREATE TRIGGER trg_svc_catalogs_storefront_slugs "
            "AFTER INSERT OR UPDATE OF slug OR DELETE ON svc_catalogs "
            "FOR EACH ROW EXECUTE FUNCTION storefront_slugs_sync('catalog')"
        )
    )
    op.execute(
        sa.text(
            "CREATE TRIGGER trg_services_storefront_slugs "
            "AFTER INSERT OR UPDATE OF slug OR DELETE ON services "
            "FOR EACH ROW EXECUTE FUNCTION storefront_slugs_sync('service')"
        )
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_services_storefront_slugs ON services")
    op.execute("DROP TRIGGER IF EXISTS trg_svc_catalogs_storefront_slugs ON svc_catalogs")
    op.execute("DROP FUNCTION IF EXISTS storefront_slugs_sync()")
    op.drop_table("storefront_slugs")
