"""Пул цифровых ключей услуги (ServiceKeysModel) + менеджер (ServiceKeysMngr)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from enums import PriceType
from models import Base
from security.sec.box import SecBox
from utils.datetime_utils import utc_now

DEFAULT_POOL_KEY = ""


def tier_codes_for_service(service: Any) -> list[str]:
    """Коды тарифов услуги в порядке конфигурации (пусто для не-tariff услуг)."""
    if getattr(service, "price_type", None) != PriceType.TIERED:
        return []
    cfg = getattr(service, "pricing_config", None) or {}
    tiers = cfg.get("tiers") if isinstance(cfg, dict) else None
    codes: list[str] = []
    if isinstance(tiers, list):
        for tier in tiers:
            if not isinstance(tier, dict):
                continue
            code = tier.get("code")
            if code and str(code) not in codes:
                codes.append(str(code))
    return codes


def tier_title_for_service(service: Any, tier_code: str) -> str | None:
    """Название тарифа по коду (для админских остатков)."""
    cfg = getattr(service, "pricing_config", None) or {}
    tiers = cfg.get("tiers") if isinstance(cfg, dict) else None
    if isinstance(tiers, list):
        for tier in tiers:
            if isinstance(tier, dict) and str(tier.get("code") or "") == tier_code:
                title = tier.get("title")
                return str(title) if title else None
    return None


def resolve_key_pool(
    service: Any,
    pool_key: str | None = None,
    tier_code: str | None = None,
    *,
    required: bool = False,
) -> str | None:
    """Нормализовать и проверить ключ пула для услуги.

    Для fixed/прочих услуг единственный пул — ``""``. Для tiered пул равен
    коду тарифа; при ``required=True`` его нужно передать явно. Если фильтр не
    задан и ``required=False``, для tiered возвращается ``None`` (все пулы).
    """
    raw_pool = pool_key.strip() if isinstance(pool_key, str) else None
    raw_tier = tier_code.strip() if isinstance(tier_code, str) else None
    if raw_pool and raw_tier and raw_pool != raw_tier:
        raise ValueError("pool_key and tier_code must match")
    raw = raw_tier or raw_pool or ""

    if getattr(service, "price_type", None) == PriceType.TIERED:
        codes = tier_codes_for_service(service)
        if not raw:
            if required:
                raise ValueError("tier_code (pool_key) is required for tiered key services")
            return None
        if raw not in codes:
            raise ValueError(
                f"unknown tier_code {raw!r} for service {getattr(service, 'id', None)}"
            )
        return raw

    if raw:
        raise ValueError("pool_key/tier_code is only supported for tiered key services")
    return DEFAULT_POOL_KEY


def key_pool_for_order(service: Any, order_config: dict | None) -> str:
    """Пул выдачи для конкретного заказа (по выбранному тарифу)."""
    if getattr(service, "price_type", None) != PriceType.TIERED:
        return DEFAULT_POOL_KEY
    tier = (order_config or {}).get("tier")
    code = tier.get("code") if isinstance(tier, dict) else None
    if not code:
        raise RuntimeError("tier_code is required for tiered key delivery")
    code_s = str(code)
    codes = tier_codes_for_service(service)
    if codes and code_s not in codes:
        raise RuntimeError(f"unknown tier_code {code_s!r} for key delivery")
    return code_s


class ServiceKeysModel(Base):
    """Цифровые ключи для выдачи, если услуга - цифровой ключ"""

    __tablename__ = "digi_keys"
    __table_args__ = (
        Index(
            "ix_digi_keys_service_pool_unused",
            "service_id",
            "pool_key",
            "id",
            postgresql_where=text("is_used IS FALSE"),
        ),
        Index(
            "ix_digi_keys_service_pool_reserved",
            "service_id",
            "pool_key",
            "reserved_order_id",
            postgresql_where=text(
                "is_used IS FALSE AND reserved_order_id IS NOT NULL"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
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

    service_id: Mapped[int] = mapped_column(
        ForeignKey("services.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # Стабильный ключ пула: "" для fixed, tier.code для tiered.
    pool_key: Mapped[str] = mapped_column(
        Text,
        default=DEFAULT_POOL_KEY,
        server_default="",
        nullable=False,
    )
    # Хранится зашифрованным через SecBox (Fernet) — см. ServiceKeysMngr.
    # Text, а не String(N): шифротекст длиннее исходного значения.
    value: Mapped[str] = mapped_column(Text, nullable=False)
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("user_services.id", ondelete="SET NULL"), nullable=True
    )
    # Мягкий резерв под pending-заказ: ключ не считается доступным другим
    # заказам до reserved_until, но остаётся is_used=False.
    reserved_order_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reserved_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_used: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ServiceKeysMngr:
    """CRUD для цифровых ключей услуг. Значения ключей хранятся зашифрованными."""

    def __init__(self, session: AsyncSession, box: SecBox) -> None:
        self.s = session
        self.box = box

    async def by_id(self, key_id: int) -> ServiceKeysModel | None:
        return await self.s.get(ServiceKeysModel, key_id)

    async def list_for_service(
        self, service_id: int, pool_key: str | None = None
    ) -> list[ServiceKeysModel]:
        stmt = select(ServiceKeysModel).where(ServiceKeysModel.service_id == service_id)
        if pool_key is not None:
            stmt = stmt.where(ServiceKeysModel.pool_key == pool_key)
        rows = await self.s.scalars(stmt.order_by(ServiceKeysModel.id))
        return list(rows)

    @staticmethod
    def _available_condition():
        now = utc_now()
        return or_(
            ServiceKeysModel.reserved_order_id.is_(None),
            ServiceKeysModel.reserved_until.is_(None),
            ServiceKeysModel.reserved_until < now,
        )

    async def list_available(
        self, service_id: int, pool_key: str | None = None
    ) -> list[ServiceKeysModel]:
        stmt = select(ServiceKeysModel).where(
            ServiceKeysModel.service_id == service_id,
            ServiceKeysModel.is_used.is_(False),
            self._available_condition(),
        )
        if pool_key is not None:
            stmt = stmt.where(ServiceKeysModel.pool_key == pool_key)
        rows = await self.s.scalars(stmt.order_by(ServiceKeysModel.id))
        return list(rows)

    async def count_available(
        self, service_id: int, pool_key: str | None = None
    ) -> int:
        """Сколько доступных ключей осталось (``pool_key=None`` — по всем пулам)."""
        stmt = (
            select(func.count())
            .select_from(ServiceKeysModel)
            .where(
                ServiceKeysModel.service_id == service_id,
                ServiceKeysModel.is_used.is_(False),
                self._available_condition(),
            )
        )
        if pool_key is not None:
            stmt = stmt.where(ServiceKeysModel.pool_key == pool_key)
        n = await self.s.scalar(stmt)
        return int(n or 0)

    async def count_available_by_pool(self, service_id: int) -> dict[str, int]:
        """Доступные ключи в разрезе пулов: ``{pool_key: available}``."""
        rows = await self.s.execute(
            select(ServiceKeysModel.pool_key, func.count())
            .where(
                ServiceKeysModel.service_id == service_id,
                ServiceKeysModel.is_used.is_(False),
                self._available_condition(),
            )
            .group_by(ServiceKeysModel.pool_key)
        )
        return {str(pool or ""): int(cnt or 0) for pool, cnt in rows.all()}

    async def reserve_for_order(
        self,
        service_id: int,
        order_id: int,
        ttl_sec: int,
        pool_key: str | None = DEFAULT_POOL_KEY,
    ) -> bool:
        """Мягко зарезервировать свободный ключ выбранного пула под pending-заказ."""
        pool = pool_key or DEFAULT_POOL_KEY
        key = await self.s.scalar(
            select(ServiceKeysModel)
            .where(
                ServiceKeysModel.service_id == service_id,
                ServiceKeysModel.pool_key == pool,
                ServiceKeysModel.is_used.is_(False),
                self._available_condition(),
            )
            .order_by(ServiceKeysModel.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if key is None:
            return False
        key.reserved_order_id = order_id
        key.reserved_until = utc_now() + timedelta(seconds=max(1, ttl_sec))
        await self.s.flush()
        return True

    async def release_for_order(self, order_id: int) -> list[tuple[int, str]]:
        """Снять soft-резерв ключей заказа; вернуть затронутые ``(service_id, pool)``."""
        rows = list(
            await self.s.scalars(
                select(ServiceKeysModel)
                .where(ServiceKeysModel.reserved_order_id == order_id)
                .with_for_update()
            )
        )
        affected: set[tuple[int, str]] = set()
        for key in rows:
            affected.add((int(key.service_id), str(key.pool_key or "")))
            key.reserved_order_id = None
            key.reserved_until = None
        await self.s.flush()
        return sorted(affected)

    async def create(
        self,
        service_id: int,
        value: str,
        pool_key: str | None = DEFAULT_POOL_KEY,
    ) -> ServiceKeysModel:
        """Создать один ключ (значение шифруется перед сохранением)."""
        key = ServiceKeysModel(
            service_id=service_id,
            pool_key=pool_key or DEFAULT_POOL_KEY,
            value=self.box.seal(value),
        )
        self.s.add(key)
        await self.s.flush()
        return key

    async def create_batch(
        self,
        service_id: int,
        values: list[str],
        pool_key: str | None = DEFAULT_POOL_KEY,
    ) -> tuple[list[ServiceKeysModel], int]:
        """Массово добавить ключи в пул (готовый список — без парсинга).

        Дедупликация — только в пределах присланного списка (сравнение открытых
        значений против уже сохранённых в БД потребовало бы расшифровки всего
        пула и не выполняется).

        :arg service_id: услуга, к которой относится пул.
        :arg values: список открытых значений ключей.
        :arg pool_key: пул (``""`` для fixed, код тарифа для tiered).
        :return: (созданные ключи, число пропущенных дублей внутри запроса).
        """
        seen: set[str] = set()
        created: list[ServiceKeysModel] = []
        skipped = 0
        pool = pool_key or DEFAULT_POOL_KEY
        for value in values:
            value = value.strip()
            if not value or value in seen:
                skipped += 1
                continue
            seen.add(value)
            key = ServiceKeysModel(
                service_id=service_id,
                pool_key=pool,
                value=self.box.seal(value),
            )
            self.s.add(key)
            created.append(key)
        await self.s.flush()
        return created, skipped

    def reveal(self, key: ServiceKeysModel) -> str:
        """Расшифровать значение ключа (только для ``ownersec.servicekeys.read``)."""
        return self.box.open(key.value)

    async def delete(self, key_id: int) -> None:
        key = await self.by_id(key_id)
        if key is None:
            return
        if key.is_used or key.order_id is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "used or delivered keys cannot be deleted",
            )
        await self.s.delete(key)
        await self.s.flush()


__all__ = [
    "DEFAULT_POOL_KEY",
    "ServiceKeysModel",
    "ServiceKeysMngr",
    "key_pool_for_order",
    "resolve_key_pool",
    "tier_codes_for_service",
    "tier_title_for_service",
]
