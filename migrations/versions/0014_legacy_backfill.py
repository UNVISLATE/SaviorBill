"""archive and backfill legacy pricing, settings and statuses

Revision ID: 0014_legacy_backfill
Revises: 0013_promo_reservations
Create Date: 2026-12-12 17:00:00.000000
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "0014_legacy_backfill"
down_revision = "0013_promo_reservations"
branch_labels = None
depends_on = None


def _archive(bind, kind: str, table: str, row_pk: str, payload: dict) -> None:
    bind.execute(
        sa.text(
            "INSERT INTO legacy_migration_archive "
            "(legacy_kind, table_name, row_pk, payload) "
            "VALUES (:kind, :table, :pk, CAST(:payload AS JSONB))"
        ),
        {
            "kind": kind,
            "table": table,
            "pk": row_pk,
            "payload": json.dumps(payload, ensure_ascii=False),
        },
    )


def _normalize_tier(plan: dict) -> dict:
    out = dict(plan)
    days = out.pop("duration_days", None)
    if out.get("duration_seconds") is None and days is not None:
        out["duration_seconds"] = int(days) * 86400
    return out


def _flatten_tiers(tiers: list) -> list[dict]:
    flat: list[dict] = []
    for item in tiers:
        if not isinstance(item, dict):
            raise RuntimeError("legacy tier entry is not an object")
        if isinstance(item.get("subtiers"), list):
            group = item.get("code") or item.get("title")
            if group is not None:
                group = str(group)[:64]
            for sub in item["subtiers"]:
                if not isinstance(sub, dict):
                    raise RuntimeError("legacy tier subtier is not an object")
                plan = _normalize_tier(sub)
                plan.setdefault("group", group)
                flat.append(plan)
        else:
            flat.append(_normalize_tier(item))
    return flat


def _migrate_service_pricing(bind) -> int:
    rows = bind.execute(
        sa.text(
            "SELECT id, pricing_config, settings, lua_script_id "
            "FROM services ORDER BY id"
        )
    ).mappings().all()
    changed = 0
    for row in rows:
        cfg = row["pricing_config"] or {}
        if not isinstance(cfg, dict):
            raise RuntimeError(f"service {row['id']}: pricing_config is not an object")
        settings = row["settings"] or {}
        if not isinstance(settings, dict):
            raise RuntimeError(f"service {row['id']}: settings is not an object")

        original = json.loads(json.dumps(cfg))
        manifest = cfg.pop("manifest", None)
        tiers = cfg.get("tiers")
        if isinstance(tiers, list):
            cfg["tiers"] = _flatten_tiers(tiers)

        script_id = row["lua_script_id"]
        if manifest:
            if "manifest" not in settings:
                settings["manifest"] = manifest
            if script_id is not None:
                raw = bind.execute(
                    sa.text("SELECT settings FROM lua_scripts WHERE id=:id"),
                    {"id": script_id},
                ).scalar()
                script_settings = raw or {}
                if not isinstance(script_settings, dict):
                    raise RuntimeError(
                        f"lua script {script_id}: settings is not an object"
                    )
                if not script_settings.get("manifest"):
                    script_settings["manifest"] = manifest
                    bind.execute(
                        sa.text(
                            "UPDATE lua_scripts SET settings=CAST(:s AS JSON) "
                            "WHERE id=:id"
                        ),
                        {
                            "id": script_id,
                            "s": json.dumps(script_settings, ensure_ascii=False),
                        },
                    )
                elif script_settings["manifest"] != manifest:
                    _archive(
                        bind,
                        "service_manifest_conflict",
                        "services",
                        str(row["id"]),
                        {"service_manifest": manifest},
                    )

        if cfg != original:
            _archive(
                bind,
                "service_pricing_config",
                "services",
                str(row["id"]),
                {"pricing_config": original},
            )
            bind.execute(
                sa.text(
                    "UPDATE services SET pricing_config=CAST(:cfg AS JSON), "
                    "settings=CAST(:settings AS JSON) WHERE id=:id"
                ),
                {
                    "id": row["id"],
                    "cfg": json.dumps(cfg, ensure_ascii=False),
                    "settings": json.dumps(settings, ensure_ascii=False),
                },
            )
            changed += 1
    return changed


def upgrade() -> None:
    bind = op.get_bind()

    op.create_table(
        "legacy_migration_archive",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("legacy_kind", sa.String(64), nullable=False),
        sa.Column("table_name", sa.String(64), nullable=False),
        sa.Column("row_pk", sa.String(64), nullable=False),
        sa.Column(
            "payload",
            JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_legacy_archive_kind",
        "legacy_migration_archive",
        ["legacy_kind"],
    )

    op.create_table(
        "bootstrap_migrations",
        sa.Column("name", sa.String(128), primary_key=True),
        sa.Column("checksum", sa.String(128), nullable=False),
        sa.Column(
            "applied_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "details",
            JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )

    # catalog.public.limit_max -> catalog.limit_max_guest
    bind.execute(
        sa.text(
            "INSERT INTO legacy_migration_archive "
            "(legacy_kind, table_name, row_pk, payload) "
            "SELECT 'setting', 'settings', key, "
            "jsonb_build_object('key', key, 'value', value) "
            "FROM settings WHERE key='catalog.public.limit_max'"
        )
    )
    bind.execute(
        sa.text(
            "INSERT INTO settings (key, value, is_secret) "
            "SELECT 'catalog.limit_max_guest', value, false "
            "FROM settings WHERE key='catalog.public.limit_max' "
            "ON CONFLICT (key) DO NOTHING"
        )
    )
    bind.execute(
        sa.text("DELETE FROM settings WHERE key='catalog.public.limit_max'")
    )

    # PayStatus.WAIT -> REVIEW
    bind.execute(
        sa.text(
            "INSERT INTO legacy_migration_archive "
            "(legacy_kind, table_name, row_pk, payload) "
            "SELECT 'payment_status', 'payments', id::text, "
            "jsonb_build_object('status', status) "
            "FROM payments WHERE status='wait'"
        )
    )
    bind.execute(
        sa.text("UPDATE payments SET status='review' WHERE status='wait'")
    )

    # actions are kept only in the archive; runtime no longer reads them.
    bind.execute(
        sa.text(
            "INSERT INTO legacy_migration_archive "
            "(legacy_kind, table_name, row_pk, payload) "
            "SELECT 'service_actions', 'services', id::text, "
            "jsonb_build_object('actions', actions::jsonb) "
            "FROM services "
            "WHERE actions IS NOT NULL "
            "AND jsonb_array_length(actions::jsonb) > 0"
        )
    )
    bind.execute(
        sa.text(
            "INSERT INTO legacy_migration_archive "
            "(legacy_kind, table_name, row_pk, payload) "
            "SELECT 'user_service_actions', 'user_services', id::text, "
            "jsonb_build_object('actions', actions::jsonb) "
            "FROM user_services "
            "WHERE actions IS NOT NULL "
            "AND jsonb_array_length(actions::jsonb) > 0"
        )
    )

    _migrate_service_pricing(bind)


def downgrade() -> None:
    # Archive and backfill are intentionally not reversible: restoring raw
    # secrets/legacy JSON would reintroduce the unsafe format.
    op.drop_table("bootstrap_migrations")
    op.drop_index("ix_legacy_archive_kind", table_name="legacy_migration_archive")
    op.drop_table("legacy_migration_archive")
