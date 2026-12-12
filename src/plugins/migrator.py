"""Подсистема SQL-миграций и изоляции схем PostgreSQL для плагинов ядра."""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Any
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger("plugins.migrator")

SLUG_PATTERN = re.compile(r"^[a-z0-9_-]{2,64}$")
_DOLLAR_TAG_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


def _like_escape(value: str) -> str:
    """Экранировать ``%``/``_`` для LIKE-префикса настроек плагина."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def split_sql_statements(sql: str) -> list[str]:
    """Разбить SQL-скрипт по top-level `;` (учитывая строки, комментарии и `$tag$...$tag$`).

    Корректно сохраняет тела функций/триггеров PL/pgSQL и строковые литералы,
    содержащие `;`, без преждевременного разрезания.
    """
    statements: list[str] = []
    n = len(sql)
    i = 0
    start = 0
    has_code = False

    while i < n:
        ch = sql[i]

        # Однострочный комментарий -- ... \n
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            newline = sql.find("\n", i + 2)
            i = n if newline == -1 else newline + 1
            continue

        # Блочный комментарий /* ... */ (поддержка вложенности PostgreSQL)
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql[i] == "/" and i + 1 < n and sql[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue

        # Строковый литерал '...'
        if ch == "'":
            has_code = True
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue

        # Двойные кавычки "..."
        if ch == '"':
            has_code = True
            i += 1
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue

        # Dollar-quoted блок $$...$$ или $tag$...$tag$
        if ch == "$":
            m = _DOLLAR_TAG_RE.match(sql, i)
            if m:
                has_code = True
                tag = m.group(0)
                end_pos = sql.find(tag, m.end())
                i = n if end_pos == -1 else end_pos + len(tag)
                continue

        if ch == ";":
            stmt = sql[start:i].strip()
            if stmt and has_code:
                statements.append(stmt)
            i += 1
            start = i
            has_code = False
            continue

        if not ch.isspace():
            has_code = True
        i += 1

    tail = sql[start:].strip()
    if tail and has_code:
        statements.append(tail)
    return statements


class PluginMigrator:
    """Управление изолированными схемами PostgreSQL (plugin_{slug}) и миграциями."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self.sm = sessionmaker

    def sanitize_slug(self, slug: str) -> str:
        """Валидация slug плагина для безопасной подстановки в имена схем."""
        clean = slug.strip().lower()
        if not SLUG_PATTERN.match(clean):
            raise ValueError(
                f"Invalid plugin slug: '{slug}'. Must be 2-64 alphanumeric chars, hyphens or underscores."
            )
        return clean.replace("-", "_")

    async def init_migration_table(self) -> None:
        """Создать системную таблицу учёта миграций плагинов в public, если не создана."""
        ddl = """
        CREATE TABLE IF NOT EXISTS public.plugin_migrations (
            id SERIAL PRIMARY KEY,
            plugin_slug VARCHAR(64) NOT NULL,
            migration_file VARCHAR(255) NOT NULL,
            checksum VARCHAR(64) NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(plugin_slug, migration_file)
        );
        """
        async with self.sm() as session:
            await session.execute(text(ddl))
            await session.commit()

    async def apply_migrations(self, slug: str, migrations_dir: Path) -> list[str]:
        """Применить все новые .sql миграции плагина в изолированной схеме plugin_{slug}."""
        slug = self.sanitize_slug(slug)
        schema_name = f"plugin_{slug}"

        await self.init_migration_table()

        if not migrations_dir.exists() or not migrations_dir.is_dir():
            # Если папки миграций нет, просто гарантируем наличие схемы
            async with self.sm() as session:
                await session.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema_name}";'))
                await session.commit()
            return []

        # Собираем и сортируем .sql файлы (например, 001_initial.sql, 002_add_index.sql)
        sql_files = sorted(
            [f for f in migrations_dir.iterdir() if f.is_file() and f.suffix == ".sql"],
            key=lambda x: x.name,
        )

        applied: list[str] = []

        async with self.sm() as session:
            # 1. Гарантируем наличие схемы плагина
            await session.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema_name}";'))

            # 2. Получаем список уже применённых миграций для этого плагина
            res = await session.execute(
                text(
                    "SELECT migration_file, checksum FROM public.plugin_migrations WHERE plugin_slug = :slug"
                ),
                {"slug": slug},
            )
            applied_map = {row[0]: row[1] for row in res.fetchall()}

            # 3. Применяем новые миграции
            for f in sql_files:
                filename = f.name
                content = f.read_text(encoding="utf-8")
                checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()

                if filename in applied_map:
                    if applied_map[filename] != checksum:
                        raise RuntimeError(
                            f"Migration {filename} for plugin '{slug}' was modified after being applied"
                        )
                    continue

                logger.info(f"Applying migration '{filename}' for plugin '{slug}' in schema '{schema_name}'...")

                # Устанавливаем search_path на схему плагина с fallback на public
                await session.execute(text(f'SET LOCAL search_path TO "{schema_name}", public;'))

                # Исполняем SQL файл миграции по отдельным top-level выражениям
                # (сохраняя PL/pgSQL-блоки $$...$$ и совместимость с asyncpg)
                for stmt in split_sql_statements(content):
                    await session.execute(text(stmt))

                # Записываем в реестр применённых миграций
                await session.execute(
                    text(
                        """
                        INSERT INTO public.plugin_migrations (plugin_slug, migration_file, checksum)
                        VALUES (:slug, :filename, :checksum);
                        """
                    ),
                    {"slug": slug, "filename": filename, "checksum": checksum},
                )
                applied.append(filename)

            await session.commit()

        return applied

    async def get_schema_size(self, slug: str) -> dict[str, Any]:
        """Получить объём дискового пространства, занимаемый схемой плагина в БД."""
        slug = self.sanitize_slug(slug)
        schema_name = f"plugin_{slug}"

        query = text(
            """
            SELECT 
                COALESCE(SUM(pg_total_relation_size(c.oid)), 0)::bigint AS bytes,
                pg_size_pretty(COALESCE(SUM(pg_total_relation_size(c.oid)), 0)) AS pretty
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = :schema_name;
            """
        )
        async with self.sm() as session:
            res = await session.execute(query, {"schema_name": schema_name})
            row = res.mappings().one()
            return {"bytes": row["bytes"], "pretty": row["pretty"]}

    async def drop_schema_data(self, slug: str) -> None:
        """Полная очистка данных плагина: DROP SCHEMA plugin_{slug} CASCADE."""
        raw_slug = slug
        sanitized_slug = self.sanitize_slug(slug)
        schema_name = f"plugin_{sanitized_slug}"

        async with self.sm() as session:
            await session.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE;'))
            await session.execute(
                text(
                    "DELETE FROM public.plugin_migrations "
                    "WHERE plugin_slug IN (:raw_slug, :sanitized_slug);"
                ),
                {"raw_slug": raw_slug, "sanitized_slug": sanitized_slug},
            )
            # Удаляем настройки плагина из public.system_settings
            await session.execute(
                text(
                    "DELETE FROM public.system_settings "
                    "WHERE key LIKE :raw_prefix ESCAPE '\\' "
                    "OR key LIKE :sanitized_prefix ESCAPE '\\';"
                ),
                {
                    "raw_prefix": f"plugin.{_like_escape(raw_slug)}.%",
                    "sanitized_prefix": f"plugin.{_like_escape(sanitized_slug)}.%",
                },
            )
            await session.commit()
            logger.info(f"Dropped schema '{schema_name}' and associated plugin settings.")


__all__ = ["PluginMigrator"]
