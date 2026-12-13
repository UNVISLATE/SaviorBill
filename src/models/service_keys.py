"""Пул цифровых ключей услуги (ServiceKeysModel) + менеджер (ServiceKeysMngr)."""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import (
    Index,
    func,
    text,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from models import Base
from utils.datetime_utils import utc_now
from security.sec.box import SecBox


class ServiceKeysModel(Base):
    """Цифровые ключи для выдачи, если услуга - цифровой ключ"""

    __tablename__ = "digi_keys"
    __table_args__ = (
        Index(
            "ix_digi_keys_service_unused",
            "service_id",
            "id",
            postgresql_where=text("is_used IS FALSE"),
        ),
        Index(
            "ix_digi_keys_reserved",
            "service_id",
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

    async def list_for_service(self, service_id: int) -> list[ServiceKeysModel]:
        rows = await self.s.scalars(
            select(ServiceKeysModel)
            .where(ServiceKeysModel.service_id == service_id)
            .order_by(ServiceKeysModel.id)
        )
        return list(rows)

    @staticmethod
    def _available_condition():
        now = utc_now()
        return or_(
            ServiceKeysModel.reserved_order_id.is_(None),
            ServiceKeysModel.reserved_until.is_(None),
            ServiceKeysModel.reserved_until < now,
        )

    async def list_available(self, service_id: int) -> list[ServiceKeysModel]:
        rows = await self.s.scalars(
            select(ServiceKeysModel)
            .where(
                ServiceKeysModel.service_id == service_id,
                ServiceKeysModel.is_used.is_(False),
                self._available_condition(),
            )
            .order_by(ServiceKeysModel.id)
        )
        return list(rows)

    async def count_available(self, service_id: int) -> int:
        """Сколько неиспользованных ключей осталось у услуги (для ``out_of_stock``)."""
        n = await self.s.scalar(
            select(func.count())
            .select_from(ServiceKeysModel)
            .where(
                ServiceKeysModel.service_id == service_id,
                ServiceKeysModel.is_used.is_(False),
                self._available_condition(),
            )
        )
        return int(n or 0)

    async def reserve_for_order(
        self, service_id: int, order_id: int, ttl_sec: int
    ) -> bool:
        """Мягко зарезервировать свободный ключ под pending-заказ."""
        key = await self.s.scalar(
            select(ServiceKeysModel)
            .where(
                ServiceKeysModel.service_id == service_id,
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

    async def release_for_order(self, order_id: int) -> int:
        """Снять soft-резерв ключей, привязанный к заказу."""
        rows = list(
            await self.s.scalars(
                select(ServiceKeysModel)
                .where(ServiceKeysModel.reserved_order_id == order_id)
                .with_for_update()
            )
        )
        for key in rows:
            key.reserved_order_id = None
            key.reserved_until = None
        await self.s.flush()
        return len(rows)

    async def create(self, service_id: int, value: str) -> ServiceKeysModel:
        """Создать один ключ (значение шифруется перед сохранением)."""
        key = ServiceKeysModel(service_id=service_id, value=self.box.seal(value))
        self.s.add(key)
        await self.s.flush()
        return key

    async def create_batch(
        self, service_id: int, values: list[str]
    ) -> tuple[list[ServiceKeysModel], int]:
        """Массово добавить ключи (готовый список — без парсинга свободного текста).

        Дедупликация — только в пределах присланного списка (сравнение открытых
        значений против уже сохранённых в БД потребовало бы расшифровки всего
        пула и не выполняется).

        :arg service_id: услуга, к которой относится пул.
        :arg values: список открытых значений ключей.
        :return: (созданные ключи, число пропущенных дублей внутри запроса).
        """
        seen: set[str] = set()
        created: list[ServiceKeysModel] = []
        skipped = 0
        for value in values:
            value = value.strip()
            if not value or value in seen:
                skipped += 1
                continue
            seen.add(value)
            key = ServiceKeysModel(service_id=service_id, value=self.box.seal(value))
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


__all__ = ["ServiceKeysModel", "ServiceKeysMngr"]
