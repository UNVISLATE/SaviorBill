"""Окружение Alembic (async, asyncpg).

URL и metadata подтягиваются из приложения: AppConfig + models.Base.
"""

from __future__ import annotations

import asyncio
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy.pool import NullPool

# Делаем пакет src импортируемым (локальный запуск из корня репозитория).
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from models import Base  # noqa: E402
from core.config import AppConfig  # noqa: E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _url() -> str:
    return AppConfig().db_url.render_as_string(hide_password=False)


def run_migrations_offline() -> None:
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run(connection) -> None:
    locked = False
    if connection.dialect.name == "postgresql":
        # Session-level advisory lock persists across transactions; commit it
        # immediately so it does not become the outer transaction of migrations.
        connection.execute(
            text("SELECT pg_advisory_lock(hashtext('saviorbill_alembic_migrations'))")
        )
        connection.commit()
        locked = True
    try:
        context.configure(
            connection=connection, target_metadata=target_metadata, compare_type=True
        )
        with context.begin_transaction():
            context.run_migrations()
        # Explicitly commit the migration transaction before releasing the lock;
        # otherwise the rollback in finally would discard a fresh install.
        if connection.in_transaction():
            connection.commit()
    finally:
        if connection.in_transaction():
            connection.rollback()
        if locked:
            connection.execute(
                text("SELECT pg_advisory_unlock(hashtext('saviorbill_alembic_migrations'))")
            )
            connection.commit()


async def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _url()
    engine = async_engine_from_config(section, prefix="sqlalchemy.", poolclass=NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(_do_run)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
