"""grant operations namespace to base admin roles

Revision ID: 0016_operations_perms
Revises: 0015_legacy_drop
Create Date: 2026-12-13 00:10:00.000000
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa


revision = "0016_operations_perms"
down_revision = "0015_legacy_drop"
branch_labels = None
depends_on = None


def _perms(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def upgrade() -> None:
    bind = op.get_bind()
    for key in ("admin", "manager"):
        raw = bind.execute(
            sa.text("SELECT perms FROM roles WHERE key=:k"), {"k": key}
        ).scalar()
        perms = _perms(raw)
        if perms is None or "operations" in perms:
            continue
        perms = {**perms, "operations": True}
        bind.execute(
            sa.text("UPDATE roles SET perms=CAST(:p AS JSON) WHERE key=:k"),
            {"k": key, "p": json.dumps(perms, ensure_ascii=False)},
        )


def downgrade() -> None:
    # Право operations могло быть расширено вручную после миграции; откат
    # намеренно не удаляет его, чтобы не отобрать доступ у staff.
    pass
