"""Одноразовый перенос legacy-секретов в формат ``enc:v1:``.

Запускается entrypoint'ом после ``alembic upgrade head`` и до старта
приложения. Повторный запуск безопасен: имя шага фиксировано, а несовпадение
checksum означает, что код миграции изменился, и startup должен упасть, а не
переиграть данные.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from core.config import AppConfig
from dependencies.sec import make_secbox
from security.sec.box import SecBox
from security.sec.secrets.resolve import resolve_secrets

log = logging.getLogger("saviorbill.bootstrap.legacy")

LEGACY_NAME = "legacy_2026_12_cleanup"
LEGACY_CHECKSUM = hashlib.sha256(
    b"legacy_2026_12_cleanup:secrets:v1:enc-v1-strict"
).hexdigest()

_ENC_V1 = "enc:v1:"


@dataclass(frozen=True)
class SecretColumn:
    table: str
    column: str
    pk: str
    where: str = ""


SECRET_COLUMNS: tuple[SecretColumn, ...] = (
    SecretColumn("digi_keys", "value", "id"),
    SecretColumn("settings", "value", "key", "is_secret IS TRUE"),
    SecretColumn("pay_providers", "secrets_enc", "id"),
    SecretColumn("oauth_cfg", "secrets_enc", "id"),
    SecretColumn("fx_sources", "api_key_enc", "id"),
    SecretColumn("accounts", "totp_secret", "id"),
)


class LegacyShapeError(RuntimeError):
    """Данные не соответствуют известной форме — миграция не выполняется."""


async def _marker(
    session: AsyncSession, name: str, checksum: str, details: dict[str, Any]
) -> None:
    await session.execute(
        text(
            "INSERT INTO bootstrap_migrations (name, checksum, details) "
            "VALUES (:name, :checksum, CAST(:details AS JSONB))"
        ),
        {
            "name": name,
            "checksum": checksum,
            "details": json.dumps(details, ensure_ascii=False),
        },
    )


async def _existing_checksum(session: AsyncSession, name: str) -> str | None:
    return await session.scalar(
        text("SELECT checksum FROM bootstrap_migrations WHERE name=:name"),
        {"name": name},
    )


def _classify(value: str) -> str:
    if value.startswith(_ENC_V1):
        return "current"
    if value.startswith("enc:v"):
        raise LegacyShapeError("unknown secret envelope version")
    if value.startswith("enc:"):
        return "legacy_enc"
    return "plaintext"


async def _collect(
    session: AsyncSession, box: SecBox
) -> tuple[dict[str, int], list[tuple[str, str, str, str]]]:
    """Посчитать и проверить все известные секретные колонки.

    :return: счётчики по таблицам и список ``(table, pk, column, sealed)``
        для записи. Открытые значения наружу не возвращаются.
    """
    counts: dict[str, int] = {}
    updates: list[tuple[str, str, str, str]] = []
    for spec in SECRET_COLUMNS:
        where = f"WHERE {spec.column} IS NOT NULL AND {spec.column} <> ''"
        if spec.where:
            where += f" AND {spec.where}"
        rows = await session.execute(
            text(
                f"SELECT {spec.pk} AS pk, {spec.column} AS value "
                f"FROM {spec.table} {where}"
            )
        )
        changed = 0
        for row in rows.mappings():
            kind = _classify(row["value"])
            if kind == "current":
                continue
            try:
                plain = box.open(
                    row["value"], allow_plaintext=True, allow_legacy=True
                )
            except RuntimeError as exc:
                raise LegacyShapeError(
                    f"{spec.table}.{spec.column}: cannot decrypt legacy secret"
                ) from exc
            if not plain:
                continue
            updates.append(
                (spec.table, str(row["pk"]), spec.column, box.seal(plain))
            )
            changed += 1
        counts[spec.table] = changed
    return counts, updates


async def run(
    cfg: AppConfig,
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    """Выполнить (или проверить) одноразовый перенос.

    :arg dry_run: только проверить форму и показать план, ничего не записывая.
    :raises LegacyShapeError: неизвестный формат/повреждённый секрет.
    :raises RuntimeError: checksum уже применённой миграции не совпадает.
    """
    box = make_secbox(cfg)
    async with sessionmaker() as session:
        async with session.begin():
            if await session.scalar(text("SELECT to_regclass('bootstrap_migrations')")) is None:
                raise RuntimeError(
                    "bootstrap_migrations is missing; run alembic upgrade head first"
                )
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:name))"),
                {"name": f"bootstrap:{LEGACY_NAME}"},
            )
            existing = await _existing_checksum(session, LEGACY_NAME)
            if existing is not None and existing != LEGACY_CHECKSUM:
                raise RuntimeError(
                    "legacy migration was already applied by a different code version"
                )
            if existing is not None:
                return {"status": "skipped", "name": LEGACY_NAME}

            counts, updates = await _collect(session, box)
            if dry_run:
                return {
                    "status": "dry-run",
                    "name": LEGACY_NAME,
                    "counts": counts,
                    "rows": len(updates),
                }

            for table, pk, column, sealed in updates:
                pk_value: str | int = pk if table == "settings" else int(pk)
                await session.execute(
                    text(
                        f"UPDATE {table} SET {column}=:value "
                        f"WHERE {('key' if table == 'settings' else 'id')}=:pk"
                    ),
                    {"value": sealed, "pk": pk_value},
                )
            await _marker(
                session,
                LEGACY_NAME,
                LEGACY_CHECKSUM,
                {"counts": counts, "rows": len(updates)},
            )
            log.info("legacy secrets migrated: %s rows", len(updates))
            return {
                "status": "applied",
                "name": LEGACY_NAME,
                "counts": counts,
                "rows": len(updates),
            }


async def _main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="dry-run: проверить форму и показать план без записи (по умолчанию)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="применить перенос; без флага выполняется только проверка",
    )
    args = parser.parse_args()
    if args.check and args.apply:
        parser.error("--check and --apply are mutually exclusive")
    dry_run = not args.apply
    cfg = AppConfig()
    resolve_secrets(cfg)
    engine = create_async_engine(cfg.db_url)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    try:
        result = await run(cfg, sm, dry_run=dry_run)
    finally:
        await engine.dispose()
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(_main())


__all__ = [
    "LEGACY_CHECKSUM",
    "LEGACY_NAME",
    "LegacyShapeError",
    "SECRET_COLUMNS",
    "run",
]
