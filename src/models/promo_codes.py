"""Промокоды (PromoCodesModel) + менеджер (PromoCodesMngr)."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from fastapi import HTTPException, status
from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Select,
    String,
    func,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from enums import DiscountType, PromoKind
from models import Base
from models.promo_catalogs import PromoCatalogsModel
from utils.datetime_utils import utc_now

if TYPE_CHECKING:
    from models.promo_reservation import PromoReservationsModel


class PromoCodesModel(Base):
    """Промокод — набор символов с лимитом активаций и сроком."""

    __tablename__ = "promocodes"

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

    code: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False
    )
    catalog_id: Mapped[int] = mapped_column(
        ForeignKey("promo_catalogs.id", ondelete="CASCADE"), index=True, nullable=False
    )

    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    used_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    valid_to: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class PromoCodesMngr:
    """Операции с промокодами (поведение берётся из каталога)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def list_for(self, catalog_id: int) -> list[PromoCodesModel]:
        """Коды конкретного каталога.

        :arg catalog_id: идентификатор каталога.
        :return: список промокодов каталога.
        """
        rows = await self.s.scalars(self.stmt_for(catalog_id))
        return list(rows)

    def stmt_for(self, catalog_id: int) -> Select:
        """Базовый select кодов каталога (для пагинации).

        :arg catalog_id: идентификатор каталога.
        :return: select без limit/offset.
        """
        return (
            select(PromoCodesModel)
            .where(PromoCodesModel.catalog_id == catalog_id)
            .order_by(PromoCodesModel.id)
        )

    async def create_batch(
        self,
        catalog_id: int,
        *,
        codes: list[str] | None = None,
        count: int = 0,
        prefix: str = "",
        max_uses: int | None = None,
        valid_to: datetime | None = None,
    ) -> list[PromoCodesModel]:
        """Создать пачку кодов в каталоге (каталог обязателен).

        :arg catalog_id: каталог, описывающий действие кодов.
        :arg codes: явные коды; если не заданы — генерируются ``count`` штук.
        :arg count: сколько случайных кодов выпустить при отсутствии ``codes``.
        :arg prefix: префикс для генерируемых кодов.
        :arg max_uses: лимит активаций (``None`` — безлимит).
        :arg valid_to: срок действия (``None`` — бессрочно).
        :return: созданные промокоды.
        """
        catalog = await self.s.get(PromoCatalogsModel, catalog_id)
        if catalog is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog not found")

        values = list(codes) if codes else [self._gen(prefix) for _ in range(count)]
        created: list[PromoCodesModel] = []
        for value in values:
            promo = PromoCodesModel(
                code=value,
                catalog_id=catalog_id,
                max_uses=max_uses,
                valid_to=valid_to,
            )
            self.s.add(promo)
            created.append(promo)
        await self.s.flush()
        return created

    @staticmethod
    def _gen(prefix: str = "") -> str:
        """Сгенерировать случайный код.

        :arg prefix: префикс кода.
        :return: строка вида ``PREFIXXXXXXXXXX``.
        """
        import secrets

        body = secrets.token_urlsafe(9).replace("-", "").replace("_", "").upper()
        return f"{prefix}{body}"[:64]

    async def load_valid(
        self,
        code: str,
        acc,
        *,
        service_id: int | None = None,
        order_id: int | None = None,
        allow_reserved: bool = False,
    ) -> PromoCodesModel:
        """Найти код, заблокировать строку и проверить активность/срок/лимиты.

        Строка аккаунта блокируется первой, затем строка промокода — единый
        порядок блокировок для всех платёжных путей, чтобы не было взаимной
        блокировки с ``UserServicesMngr.create``/``lock_account``. Лок держится
        до конца транзакции: вызывающий код обязан зафиксировать резерв или
        погашение в этой же транзакции.

        Действуют два независимых лимита:

        - код нельзя погасить дважды одним и тем же пользователем — это
          правило безусловное и не зависит от настроек каталога;
        - ``catalog.per_user`` (если задан) ограничивает количество РАЗНЫХ
          кодов этого каталога, которые пользователь может погасить всего;
          ``None`` — без такого лимита.

        :arg code: символы промокода.
        :arg acc: аккаунт, активирующий код.
        :arg service_id: услуга, к которой применяется код.
        :arg order_id: заказ, для которого берётся код (``None`` — новый заказ).
        :arg allow_reserved: разрешить собственный активный резерв (повторный
            checkout того же счёта); итоговое совпадение проверяет ``reserve``.
        :return: валидный промокод.
        """
        from models.promo_use import PromoUseModel
        from models.user import UserModel

        await self.s.scalar(
            select(UserModel.id)
            .where(UserModel.id == acc.id)
            .with_for_update()
        )

        promo = await self.s.scalar(
            select(PromoCodesModel)
            .where(PromoCodesModel.code == code)
            .with_for_update()
        )
        if promo is None or not promo.is_active:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "promo code is invalid")

        now = utc_now()
        if promo.valid_to and now > promo.valid_to:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "promo code has expired")

        reservation = await self._active_reservation(promo, acc.id, now=now)
        if reservation is not None:
            if not allow_reserved and (
                order_id is None or reservation.order_id != order_id
            ):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "promo code is reserved by another pending order",
                )
        elif promo.max_uses is not None and promo.used_count >= promo.max_uses:
            await self._purge_expired(promo)
            if promo.used_count >= promo.max_uses:
                raise HTTPException(status.HTTP_409_CONFLICT, "usage limit reached")

        catalog = await self.catalog_of(promo)
        catalog_service_id = getattr(catalog, "service_id", None)
        if (
            service_id is not None
            and catalog_service_id is not None
            and catalog_service_id != service_id
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "promo code is not valid for this service",
            )

        # Правило 1: этот конкретный код пользователь уже гасил — всегда
        # запрещено, независимо от per_user каталога.
        used_this_code = await self.s.scalar(
            select(func.count())
            .select_from(PromoUseModel)
            .where(
                PromoUseModel.promocode_id == promo.id,
                PromoUseModel.account_id == acc.id,
            )
        )
        if used_this_code >= 1:
            raise HTTPException(status.HTTP_409_CONFLICT, "promo code already used")

        # Правило 2: лимит каталога на количество РАЗНЫХ погашенных кодов.
        # Собственный резерв уже учтён в этом лимите, повторно его не считаем.
        if catalog.per_user is not None and reservation is None:
            distinct_codes_used = await self._distinct_codes_used(acc.id, catalog.id)
            if distinct_codes_used >= catalog.per_user:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "promo catalog activation limit reached",
                )
        return promo

    async def _distinct_codes_used(self, account_id: int, catalog_id: int) -> int:
        """Сколько разных кодов каталога пользователь уже занял или погасил."""
        from models.promo_reservation import PromoReservationsModel
        from models.promo_use import PromoUseModel

        used = await self.s.scalar(
            select(func.count(func.distinct(PromoUseModel.promocode_id)))
            .select_from(PromoUseModel)
            .join(PromoCodesModel, PromoUseModel.promocode_id == PromoCodesModel.id)
            .where(
                PromoCodesModel.catalog_id == catalog_id,
                PromoUseModel.account_id == account_id,
            )
        )
        reserved = await self.s.scalar(
            select(func.count(func.distinct(PromoReservationsModel.promocode_id)))
            .select_from(PromoReservationsModel)
            .join(
                PromoCodesModel,
                PromoReservationsModel.promocode_id == PromoCodesModel.id,
            )
            .where(
                PromoCodesModel.catalog_id == catalog_id,
                PromoReservationsModel.account_id == account_id,
                PromoReservationsModel.expires_at > utc_now(),
            )
        )
        return int(used or 0) + int(reserved or 0)

    async def _purge_expired(self, promo: PromoCodesModel) -> None:
        """Снять истёкшие резервы кода, если outbox-задача потерялась."""
        from models.promo_reservation import PromoReservationsModel

        rows = await self.s.scalars(
            select(PromoReservationsModel)
            .where(
                PromoReservationsModel.promocode_id == promo.id,
                PromoReservationsModel.expires_at <= utc_now(),
            )
            .with_for_update()
        )
        for row in rows:
            await self._drop_reservation(row, promo=promo, decrement=True)

    async def _active_reservation(
        self,
        promo: PromoCodesModel,
        account_id: int,
        *,
        now: datetime | None = None,
    ) -> PromoReservationsModel | None:
        """Активный резерв пользователя на этот код; истёкший освобождается."""
        from models.promo_reservation import PromoReservationsModel

        row = await self.s.scalar(
            select(PromoReservationsModel).where(
                PromoReservationsModel.promocode_id == promo.id,
                PromoReservationsModel.account_id == account_id,
            )
        )
        if row is None:
            return None
        if row.expires_at <= (now or utc_now()):
            await self._drop_reservation(row, promo=promo, decrement=True)
            return None
        return row

    async def _drop_reservation(
        self,
        row: PromoReservationsModel,
        *,
        promo: PromoCodesModel | None = None,
        decrement: bool,
    ) -> None:
        """Удалить резерв и при необходимости вернуть занятую им квоту."""
        from services.scheduler_outbox import cancel_promo_reservation_expire

        await self.s.delete(row)
        if decrement and promo is not None and (promo.used_count or 0) > 0:
            promo.used_count -= 1
        await cancel_promo_reservation_expire(self.s, row.id)

    async def reserve(
        self,
        promo: PromoCodesModel,
        acc,
        order_id: int,
        *,
        ttl_sec: int,
    ) -> PromoReservationsModel:
        """Занять квоту кода под заказ до подтверждения оплаты.

        Резерв идемпотентен для того же ``order_id``: повторный checkout
        продлевает TTL. Резерв на другой заказ того же пользователя запрещён,
        иначе один код можно было бы размножить по нескольким счетам.
        """
        from models.promo_reservation import PromoReservationsModel
        from models.user import UserModel
        from services.scheduler_outbox import schedule_promo_reservation_expire

        await self.s.scalar(
            select(UserModel.id)
            .where(UserModel.id == acc.id)
            .with_for_update()
        )

        now = utc_now()
        existing = await self._active_reservation(promo, acc.id, now=now)
        if existing is not None:
            if existing.order_id != order_id:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "promo code is reserved by another pending order",
                )
            existing.expires_at = max(
                existing.expires_at, now + timedelta(seconds=ttl_sec)
            )
            await schedule_promo_reservation_expire(
                self.s, existing.id, existing.expires_at
            )
            await self.s.flush()
            return existing

        if promo.max_uses is not None and promo.used_count >= promo.max_uses:
            await self._purge_expired(promo)
            if promo.used_count >= promo.max_uses:
                raise HTTPException(status.HTTP_409_CONFLICT, "usage limit reached")

        row = PromoReservationsModel(
            promocode_id=promo.id,
            account_id=acc.id,
            order_id=order_id,
            expires_at=now + timedelta(seconds=ttl_sec),
        )
        self.s.add(row)
        promo.used_count += 1
        await self.s.flush()
        await schedule_promo_reservation_expire(self.s, row.id, row.expires_at)
        return row

    async def catalog_of(self, promo: PromoCodesModel) -> PromoCatalogsModel:
        """Каталог, описывающий действие промокода.

        :arg promo: промокод.
        :return: активный каталог промокода.
        """
        catalog = await self.s.get(PromoCatalogsModel, promo.catalog_id)
        if catalog is None or not catalog.is_active:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "promo code catalog unavailable"
            )
        return catalog

    async def record_use(
        self, promo: PromoCodesModel, acc, order_id: int | None = None
    ) -> None:
        """Зафиксировать активацию и увеличить счётчик.

        Если под этот заказ уже был взят резерв, он становится фактом
        использования без повторного увеличения ``used_count``: квота была
        занята ещё при создании счёта.

        :arg promo: активированный код.
        :arg acc: аккаунт пользователя.
        :arg order_id: связанный заказ (если есть).
        """
        from models.promo_reservation import PromoReservationsModel
        from models.promo_use import PromoUseModel

        reservation = None
        if order_id is not None:
            reservation = await self.s.scalar(
                select(PromoReservationsModel).where(
                    PromoReservationsModel.promocode_id == promo.id,
                    PromoReservationsModel.account_id == acc.id,
                    PromoReservationsModel.order_id == order_id,
                )
            )
        if reservation is not None:
            await self._drop_reservation(reservation, promo=promo, decrement=False)
        else:
            promo.used_count += 1
        self.s.add(
            PromoUseModel(promocode_id=promo.id, account_id=acc.id, order_id=order_id)
        )
        await self.s.flush()

    async def release_for_order(self, promo_id: int, order_id: int) -> bool:
        """Снять резерв заказа, не превращая его в использование.

        :return: ``True``, если резерв существовал и был освобождён.
        """
        from models.promo_reservation import PromoReservationsModel

        promo = await self.s.scalar(
            select(PromoCodesModel)
            .where(PromoCodesModel.id == promo_id)
            .with_for_update()
        )
        if promo is None:
            return False
        reservation = await self.s.scalar(
            select(PromoReservationsModel)
            .where(
                PromoReservationsModel.promocode_id == promo_id,
                PromoReservationsModel.order_id == order_id,
            )
            .with_for_update()
        )
        if reservation is None:
            return False
        await self._drop_reservation(reservation, promo=promo, decrement=True)
        return True

    async def set_active(self, code_id: int, is_active: bool) -> PromoCodesModel:
        """Включить/выключить конкретный код (не удаляя историю активаций).

        :arg code_id: идентификатор кода.
        :arg is_active: новое значение флага.
        :return: обновлённый промокод.
        """
        promo = await self.s.get(PromoCodesModel, code_id)
        if promo is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "promo code not found")
        promo.is_active = is_active
        await self.s.flush()
        return promo

    def discount_for(
        self, catalog: PromoCatalogsModel, service, base_price: Decimal | None = None
    ) -> Decimal:
        """Рассчитать скидку каталога для услуги.

        :arg catalog: каталог промокода (kind=discount).
        :arg service: услуга, к которой применяется скидка.
        :arg base_price: опциональная базовая цена (для динамических/тарифицированных услуг).
        :return: размер скидки (не больше цены услуги).
        """
        if catalog.kind != PromoKind.DISCOUNT:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "promo code is not a discount code"
            )
        catalog_service_id = getattr(catalog, "service_id", None)
        if catalog_service_id is not None and (
            service is None or getattr(service, "id", None) != catalog_service_id
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "promo code is not valid for this service",
            )
        if (getattr(service, "settings", {}) or {}).get("allow_promotions", True) is False:
            return Decimal("0")
        target_price = base_price if base_price is not None else service.price
        if catalog.discount_type == DiscountType.PERCENT:
            disc = (target_price * catalog.value / Decimal("100")).quantize(
                Decimal("0.01")
            )
        else:
            disc = catalog.value
        return max(Decimal("0"), min(disc, target_price))

    async def quote_for(
        self, code: str, service, acc=None
    ) -> tuple[bool, Decimal, str | None]:
        """Предпоказ скидки без побочных эффектов (ничего не резервирует/не пишет).

        В отличие от :meth:`load_valid`, не требует блокировки строки и не
        считает лимиты "на пользователя", если ``acc`` не передан (публичный
        анонимный предпоказ — можно проверить только общую валидность кода).

        :return: ``(valid, discount, reason)`` — ``reason`` заполнен только
            при ``valid=False``.
        """
        # Единый ответ для всех "код не годится в принципе" случаев — иначе
        # различие reason'ов (invalid/expired/limit reached/not-discount)
        # позволяет перебором находить ещё не анонсированные промокоды по
        # факту их существования в БД.
        generic_invalid = "promo code is invalid"

        if service is not None and (getattr(service, "settings", {}) or {}).get("allow_promotions", True) is False:
            return False, Decimal("0"), "Товар не участвует в акциях"

        promo = await self.s.scalar(
            select(PromoCodesModel).where(PromoCodesModel.code == code)
        )
        if promo is None or not promo.is_active:
            return False, Decimal("0"), generic_invalid

        now = utc_now()
        if promo.valid_to and now > promo.valid_to:
            return False, Decimal("0"), generic_invalid
        if promo.max_uses is not None and promo.used_count >= promo.max_uses:
            return False, Decimal("0"), generic_invalid

        try:
            catalog = await self.catalog_of(promo)
        except HTTPException:
            return False, Decimal("0"), generic_invalid
        if catalog.kind != PromoKind.DISCOUNT:
            return False, Decimal("0"), generic_invalid
        catalog_service_id = getattr(catalog, "service_id", None)
        if catalog_service_id is not None and (
            service is None or getattr(service, "id", None) != catalog_service_id
        ):
            return False, Decimal("0"), generic_invalid

        if acc is not None:
            from models.promo_use import PromoUseModel

            used_this_code = await self.s.scalar(
                select(func.count())
                .select_from(PromoUseModel)
                .where(
                    PromoUseModel.promocode_id == promo.id,
                    PromoUseModel.account_id == acc.id,
                )
            )
            if used_this_code >= 1:
                return False, Decimal("0"), "promo code already used"
            if catalog.per_user is not None:
                distinct_codes_used = await self.s.scalar(
                    select(func.count(func.distinct(PromoUseModel.promocode_id)))
                    .select_from(PromoUseModel)
                    .join(
                        PromoCodesModel,
                        PromoUseModel.promocode_id == PromoCodesModel.id,
                    )
                    .where(
                        PromoCodesModel.catalog_id == catalog.id,
                        PromoUseModel.account_id == acc.id,
                    )
                )
                if distinct_codes_used >= catalog.per_user:
                    return False, Decimal("0"), "promo catalog activation limit reached"

        return True, self.discount_for(catalog, service), None

    async def apply_bonus(self, catalog: PromoCatalogsModel, acc) -> Decimal:
        """Зачислить бонус на бонусный баланс.

        :arg catalog: каталог промокода (kind=bonus).
        :arg acc: аккаунт пользователя.
        :return: сумма зачисленного бонуса.
        """
        if catalog.kind != PromoKind.BONUS:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "promo code is not a bonus code"
            )
        acc.bonus_balance += catalog.value
        await self.s.flush()
        return catalog.value


__all__ = ["PromoCodesModel", "PromoCodesMngr"]
