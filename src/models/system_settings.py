"""Системные настройки (SystemSettingsModel) + менеджер (SystemSettingsMngr)."""

from __future__ import annotations

from datetime import datetime
import time
from typing import Any

import valkey.asyncio as valkey
from sqlalchemy import func, Boolean, Computed, DateTime, String, Text, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from models import Base
from utils.datetime_utils import utc_now
from security.sec.box import SecBox
from core.settings_def import SettingDef, by_key, default_defs, seed_defs

# Префикс ключей кэша настроек в Valkey.
_CACHE = "settings:"
# Общий (shared между инстансами) negative-cache отсутствующих несекретных
# настроек: короткий TTL, инвалидируется через set()/invalidate().
_MISS = "settings:miss:"
_MISS_TTL_SEC = 8
# Короткий in-process L1-кэш только для горячих non-critical ключей (снижает
# число Valkey roundtrip'ов на каталоге и rate-limit без задержки критичных флагов).
_L1_TTL_SEC = 3.0
_L1_MISS = object()
_L1_CACHE: dict[tuple[int, str], tuple[float, Any]] = {}
_L1_PREFIXES = ("ratelimit.", "security.autoban.", "catalog.", "cache.")


def _is_l1_cacheable(key: str) -> bool:
    return key.startswith(_L1_PREFIXES)


class SystemSettingsModel(Base):
    """Настройка системы вида ключ-значение"""

    __tablename__ = "settings"

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        server_default=func.now(),
        nullable=False,
    )

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    # Первый '.'-сегмент key (например "smtp" для "smtp.host") — генерируется
    # СУБД (GENERATED ALWAYS AS, см. migrations/0004_settings_prefix.py), не
    # приложением: так работает и для строк, вставленных мимо
    # SystemSettingsMngr.set() (сидинг/тесты через прямой INSERT). Индекс —
    # чтобы get_group() был точечным поиском по колонке, а не LIKE/startswith
    # сканом всей таблицы. Не путать с SettingDef.group (core/settings_def.py)
    # — та группировка статическая (для каталога/админки), эта — для
    # индексированной выборки реально сохранённых строк по namespace.
    prefix: Mapped[str] = mapped_column(
        String(64), Computed("split_part(key, '.', 1)"), index=True, nullable=False
    )
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class SystemSettingsMngr:
    """Чтение/запись системных настроек с кэшем в Valkey."""

    def __init__(
        self,
        session: AsyncSession | None,
        vk: valkey.Valkey,
        box: SecBox,
        cache_ttl: int = 300,
        session_factory: Any = None,
    ) -> None:
        self.s = session
        self.vk = vk
        self.box = box
        self.cache_ttl = cache_ttl
        self._session_factory = session_factory

    async def _db_get_row(self, key: str) -> SystemSettingsModel | None:
        if self.s is not None:
            return await self.s.get(SystemSettingsModel, key)
        if self._session_factory is not None:
            async with self._session_factory() as session:
                return await session.get(SystemSettingsModel, key)
        return None

    # чтение
    async def get(self, key: str, default: str | None = None) -> str | None:
        """Получить строковое значение настройки (L1 3с для горячих ключей + Valkey)."""
        spec = by_key(key)
        known_secret = bool(spec and spec.secret)
        use_l1 = (
            self.cache_ttl > 0
            and _is_l1_cacheable(key)
            and not known_secret
        )
        vk_ns = id(self.vk)
        l1_key = (vk_ns, key)
        if use_l1:
            entry = _L1_CACHE.get(l1_key)
            if entry is not None:
                exp, val = entry
                if time.monotonic() < exp:
                    return default if val is _L1_MISS else val
                _L1_CACHE.pop(l1_key, None)

        if not known_secret:
            cached = None
            missing = None
            mget = getattr(self.vk, "mget", None)
            pair = None
            if mget is not None:
                try:
                    pair = await mget([_CACHE + key, _MISS + key])
                except TypeError:
                    pair = None
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                cached, missing = pair[0], pair[1]
            else:
                cached = await self.vk.get(_CACHE + key)
                if cached is None:
                    missing = await self.vk.get(_MISS + key)
            if cached is not None:
                if use_l1:
                    _L1_CACHE[l1_key] = (
                        time.monotonic() + min(_L1_TTL_SEC, self.cache_ttl),
                        cached,
                    )
                return cached
            if missing is not None:
                if use_l1:
                    _L1_CACHE[l1_key] = (
                        time.monotonic() + min(_L1_TTL_SEC, self.cache_ttl),
                        _L1_MISS,
                    )
                return default

        row = await self._db_get_row(key)
        if row is None or row.value is None:
            if not known_secret and (row is None or not row.is_secret):
                await self.vk.set(_MISS + key, "1", ex=_MISS_TTL_SEC)
            if use_l1:
                _L1_CACHE[l1_key] = (time.monotonic() + min(_L1_TTL_SEC, self.cache_ttl), _L1_MISS)
            return default

        value = self.box.open(row.value) if row.is_secret else row.value
        if row.is_secret or known_secret:
            # Секреты не кладём в общий Valkey/L1 в открытом виде.
            return value
        await self.vk.set(_CACHE + key, value, ex=self.cache_ttl)
        if use_l1:
            _L1_CACHE[l1_key] = (time.monotonic() + min(_L1_TTL_SEC, self.cache_ttl), value)
        return value

    async def get_typed(self, key: str, default: Any = None) -> Any:
        """Получить значение, приведённое к типу из каталога настроек."""
        raw = await self.get(key)
        if raw is None:
            return default
        spec = by_key(key)
        return spec.cast(raw) if spec else raw

    async def get_int(self, key: str, default: int | None = None) -> int | None:
        raw = await self.get(key)
        return int(raw) if raw is not None else default

    async def get_bool(self, key: str, default: bool = False) -> bool:
        raw = await self.get(key)
        if raw is None:
            return default
        return raw.strip().lower() in ("1", "true", "yes", "on")

    async def get_group(self, prefix: str) -> dict[str, str]:
        """Все настройки с заданным префиксом ключа (например ``smtp.``).

        Точечная выборка по индексированной колонке ``prefix`` (первый
        ``.``-сегмент ключа), не ``LIKE``/``startswith``-скан.
        """
        norm = prefix.split(".", 1)[0]
        rows = await self.s.scalars(
            select(SystemSettingsModel).where(SystemSettingsModel.prefix == norm)
        )
        out: dict[str, str] = {}
        for row in rows:
            if row.value is None:
                continue
            out[row.key] = self.box.open(row.value) if row.is_secret else row.value
        return out

    @staticmethod
    def _prefix_of(key: str) -> str:
        """Первый ``.``-сегмент ключа (namespace); совпадает с тем, что
        генерирует СУБД в колонке ``prefix`` — используется только там, где
        нет смысла ходить в БД (сравнения в памяти), сама колонка не
        выставляется приложением."""
        return key.split(".", 1)[0]

    # запись
    async def set(
        self, key: str, value: str | None, is_secret: bool | None = None
    ) -> None:
        """Записать настройку в БД и синхронизировать кэш Valkey.

        ``is_secret=None`` — взять признак секретности из каталога настроек
        (по умолчанию ``False`` для незарегистрированных ключей).
        """
        if is_secret is None:
            spec = by_key(key)
            is_secret = spec.secret if spec else False
        _L1_CACHE.pop((id(self.vk), key), None)

        # Гарантируем строковый тип для текстовой колонки settings.value в PostgreSQL/asyncpg
        str_value: str | None = None
        if value is not None:
            if isinstance(value, bool):
                str_value = "true" if value else "false"
            elif isinstance(value, (int, float)):
                str_value = str(value)
            elif isinstance(value, str):
                str_value = value
            else:
                str_value = str(value)

        row = await self._db_get_row(key)
        stored = self.box.seal(str_value) if (is_secret and str_value is not None) else str_value
        if row is None:
            row = SystemSettingsModel(key=key, value=stored, is_secret=is_secret)
            self.s.add(row)
        else:
            row.value = stored
            row.is_secret = is_secret
        await self.s.flush()

        if is_secret:
            await self.vk.delete(_CACHE + key)
        elif str_value is None:
            await self.vk.delete(_CACHE + key, _MISS + key)
        else:
            await self.vk.set(_CACHE + key, str_value, ex=self.cache_ttl)
            await self.vk.delete(_MISS + key)

    async def invalidate(self, key: str) -> None:
        """Сбросить кэш настройки (например, после внешней правки в БД)."""
        _L1_CACHE.pop((id(self.vk), key), None)
        await self.vk.delete(_CACHE + key, _MISS + key)

    # сидинг из окружения
    async def seed_from_env(self, cfg) -> list[str]:
        """Засеять отсутствующие настройки из окружения (первый запуск).

        Возвращает список засеянных ключей. Идемпотентно: значения, уже
        присутствующие в БД, не трогаются.
        """
        seeded: list[str] = []
        candidates = list(dict.fromkeys([*seed_defs(), *default_defs()]))
        for spec in candidates:
            existing = await self.s.get(SystemSettingsModel, spec.key)
            if existing is not None:
                if existing.value is None and spec.default is not None:
                    await self.set(spec.key, spec.default, is_secret=spec.secret)
                    seeded.append(spec.key)
                continue
            value = self._env_value(cfg, spec)
            if value is None:
                value = spec.default
            if value is None:
                continue
            await self.set(spec.key, value, is_secret=spec.secret)
            seeded.append(spec.key)
        return seeded

    @staticmethod
    def _env_value(cfg, spec: SettingDef) -> str | None:
        """Достать значение из конфига и привести к строке для хранения."""
        raw = getattr(cfg, spec.source, None) if spec.source else None
        if raw is None:
            return None
        if isinstance(raw, bool):
            return "1" if raw else "0"
        return str(raw)


__all__ = ["SystemSettingsModel", "SystemSettingsMngr"]
