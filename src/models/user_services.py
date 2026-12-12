"""Выданная пользователю услуга (UserServicesModel) + менеджер (UserServicesMngr)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from fastapi import HTTPException, status
from sqlalchemy import (
    Boolean,
    func,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    Numeric,
    String,
)
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models import Base
from enums import Delivery, PriceType, ServiceAction, UsvcStatus
from lifecycle.delivery import get_issuer
from utils.datetime_utils import utc_now
from lua.bus import LuaBus
from security.sec.box import SecBox
from services.account import lock_account
from services.pricing import apply_discount_with_floor, resolve_service_order
from services.scheduler_outbox import (
    cancel_auto_renew,
    schedule_apply_config,
    schedule_auto_renew,
    schedule_provision_poll,
    schedule_service_expire,
)

log = logging.getLogger("saviorbill.user_services")

_CENT = Decimal("0.01")


class UserServicesModel(Base):
    """Экземпляр выданной услуги (бывш. ``Order``)."""

    __tablename__ = "user_services"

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

    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True, nullable=False
    )
    service_id: Mapped[int] = mapped_column(
        ForeignKey("services.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    # Платёж, по которому выдана услуга (без FK — циклическая связь с payments).
    payment_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    # Единый статус услуги (доставка + состояние ЖЦ), см. UsvcStatus.
    status: Mapped[str] = mapped_column(
        String(16),
        default=UsvcStatus.PENDING,
        server_default=UsvcStatus.PENDING,
        index=True,
        nullable=False,
    )
    # Момент истечения услуги (для billing-loop). NULL — бессрочная.
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    # Длительность в секундах на момент выдачи (снимок service.duration).
    duration: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Снимок поддерживаемых действий услуги (для фронтенда).
    actions: Mapped[list] = mapped_column(
        JSON, default=list, server_default="[]", nullable=False
    )
    # Снимок выбора клиента при заказе (tier, components, form).
    order_config: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )
    # Параметры заказа, которые нужны Lua-скрипту при отложенной выдаче
    # (provider-paid заказ перезагружается из БД в _settle).
    order_params: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )
    # Отложенная смена тарифа/параметров на следующий период.
    pending_order_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    pending_apply_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Автопродление с баланса.
    auto_renew: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    auto_renew_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    auto_renew_last_error: Mapped[str | None] = mapped_column(String(256), nullable=True)
    price: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0"), server_default="0", nullable=False
    )
    discount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0"), server_default="0", nullable=False
    )

    # Ключ из пула (без FK — циклическая связь с digi_keys).
    digikey_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    public_data: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )
    private_data: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )
    # Имя ключа внутри public_data, который дефолтный фронтенд отрисует как
    # «выданный продукт» (напр. "product" -> public_data.product). Свободный текст.
    product_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Тип отображения продукта для фронтенда (напр. "text"/"url"). Свободный
    # текст — бэкенд его не интерпретирует, набор типов задаёт фронтенд.
    product_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Расширяемые JSONB-атрибуты плагинов (Core Plugins Engine)
    custom_public: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )
    custom_private: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )

    delivered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Сколько раз пытались выдать. Дошло до orders.delivery.max_attempts —
    # billing-loop больше не повторяет и компенсирует внутренним балансом.
    delivery_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    # Провенанс: какая версия lua-скрипта фактически выполнила последнее
    # действие ЖЦ (пин на услуге — service.lua_script_version — мог с тех пор
    # измениться). NULL — услуга не lua-delivery или ещё ни разу не исполнялась.
    lua_script_version: Mapped[int | None] = mapped_column(Integer, nullable=True)

    service: Mapped["ServiceModel"] = relationship(lazy="selectin")


from models.service import ServiceModel


class UserServicesMngr:
    """Оформление выдачи услуги и её доставка (ключ или Lua-скрипт)."""

    def __init__(
        self,
        session: AsyncSession,
        bus: LuaBus,
        box: SecBox | None = None,
        dispatcher = None,  # noqa: ANN001 — TriggerDispatcher | None
        settings = None,  # noqa: ANN001 — SystemSettingsMngr | None
    ) -> None:
        self.s = session
        self.bus = bus
        self.box = box
        self.dispatcher = dispatcher
        self.settings = settings

    # --- деньги -----------------------------------------------------------
    @staticmethod
    def _charge(
        acc,
        amount: Decimal,
        allow_bonus: bool = True,
        full_bonus_only: bool = False,
    ) -> tuple[Decimal, Decimal]:
        """Списать сумму: с учётом allow_bonus и full_bonus_only.

        Вызывающий обязан предварительно взять row-lock на аккаунт
        (:func:`services.account.lock_account`) — иначе две параллельные
        покупки прочитают один и тот же баланс.
        """
        if amount <= 0:
            return Decimal("0"), Decimal("0")
        amount = amount.quantize(_CENT, rounding=ROUND_HALF_UP)
        if not allow_bonus:
            if acc.balance < amount:
                raise HTTPException(
                    status.HTTP_402_PAYMENT_REQUIRED,
                    "insufficient funds (bonus balance cannot be used for this service)",
                )
            acc.balance -= amount
            return Decimal("0"), amount

        if full_bonus_only:
            # Разрешено либо 100% списание бонусами, либо 100% с основного баланса
            if acc.bonus_balance >= amount:
                acc.bonus_balance -= amount
                return amount, Decimal("0")
            if acc.balance >= amount:
                acc.balance -= amount
                return Decimal("0"), amount
            raise HTTPException(
                status.HTTP_402_PAYMENT_REQUIRED,
                "insufficient funds (bonus balance must cover 100% of price or pay from main balance)",
            )

        if acc.bonus_balance + acc.balance < amount:
            raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "insufficient funds")
        from_bonus = min(acc.bonus_balance, amount)
        from_balance = amount - from_bonus
        acc.bonus_balance -= from_bonus
        acc.balance -= amount - from_bonus
        return from_bonus, from_balance

    @staticmethod
    def _refund(acc, bonus_amount: Decimal, balance_amount: Decimal) -> None:
        """Вернуть списанные средства строго в тех же долях (бонусы и баланс)."""
        if bonus_amount > 0:
            acc.bonus_balance += bonus_amount.quantize(_CENT, rounding=ROUND_HALF_UP)
        if balance_amount > 0:
            acc.balance += balance_amount.quantize(_CENT, rounding=ROUND_HALF_UP)

    # --- сценарии ---------------------------------------------------------
    async def create(
        self,
        acc,
        service: ServiceModel,
        params: dict | None = None,
        discount: Decimal = Decimal("0"),
        *,
        custom_amount: Decimal | None = None,
        tier_code: str | None = None,
        components: dict | None = None,
        form: dict | None = None,
        charge: bool = True,
        deliver: bool = True,
        payment_id: int | None = None,
    ) -> UserServicesModel:
        """Создать выдачу.

        ``charge`` — списать стоимость с баланса (для оплаты с баланса).
        ``deliver`` — сразу выполнить доставку (False — отложить до оплаты
        платежом, см. :class:`PayMngr`). ``payment_id`` — привязка к платежу.
        """
        resolved = resolve_service_order(
            service,
            custom_amount=custom_amount,
            tier_code=tier_code,
            components=components,
            form=form,
        )
        base_price = resolved.price
        duration = resolved.duration
        order_config = dict(resolved.order_config)
        order_config["settings"] = resolved.effective_settings

        discount = max(Decimal("0"), min(discount, base_price))
        price = apply_discount_with_floor(
            service, resolved, discount, custom_amount=custom_amount
        )

        allow_promotions = bool((getattr(service, "settings", {}) or {}).get("allow_promotions", True))
        full_bonus_only = bool((getattr(service, "settings", {}) or {}).get("full_bonus_only", False))
        charged_bonus = Decimal("0")
        charged_balance = Decimal("0")
        if charge:
            # Блокируем строку аккаунта до чтения баланса — иначе две
            # параллельные покупки уводят баланс в минус ().
            await lock_account(self.s, acc.id)
            charged_bonus, charged_balance = self._charge(
                acc,
                price,
                allow_bonus=allow_promotions,
                full_bonus_only=full_bonus_only,
            )

        merged = dict(service.params or {})
        if params:
            merged.update(params)

        usvc = UserServicesModel(
            account_id=acc.id,
            service_id=service.id,
            payment_id=payment_id,
            status=UsvcStatus.PENDING,
            price=price,
            discount=discount,
            duration=duration,
            order_config=order_config,
            order_params=merged,
            actions=list(service.actions or []),
            private_data={
                "charged_bonus": str(charged_bonus),
                "charged_balance": str(charged_balance),
            } if charge else {},
        )
        # effective_settings нужен только в момент создания; order_params
        # сохраняются в БД для отложенной provider-paid выдачи.
        usvc.effective_settings = resolved.effective_settings
        self.s.add(usvc)
        await self.s.flush()

        if (
            not deliver
            and service.delivery == Delivery.KEY
            and self.box is not None
            and self.settings is not None
        ):
            mode = await self.settings.get("keys.reservation.mode", "none")
            if str(mode or "none").strip().lower() == "ttl":
                ttl = await self.settings.get_int("keys.reservation.ttl_sec", 1800)
                from models.service_keys import ServiceKeysMngr

                await ServiceKeysMngr(self.s, self.box).reserve_for_order(
                    service.id, usvc.id, ttl or 1800
                )

        if deliver:
            await self.deliver(
                usvc, service, acc, refund_on_fail=price if charge else Decimal("0")
            )

        return usvc

    @staticmethod
    def _apply_default_expiry(usvc: UserServicesModel) -> None:
        """Проставить expires_at из duration, если lua-скрипт его не задал."""
        if (
            usvc.status == UsvcStatus.ACTIVE
            and usvc.expires_at is None
            and usvc.duration
        ):
            usvc.expires_at = utc_now() + timedelta(seconds=usvc.duration)

    async def deliver(
        self,
        usvc: UserServicesModel,
        service: ServiceModel,
        acc,
        *,
        refund_on_fail: Decimal = Decimal("0"),
    ) -> UserServicesModel:
        """Выполнить доставку услуги (ключ или Lua). Идемпотентна по статусу.

        Конкретный способ берётся из реестра нативных интеграций
        (:func:`lifecycle.delivery.get_issuer`).
        """
        if usvc.status in (UsvcStatus.ACTIVE, UsvcStatus.PROVISIONING):
            return usvc
        try:
            issuer = get_issuer(service.delivery, self.s, self.bus, self.box, dispatcher=self.dispatcher)
            await issuer.issue(usvc, service, acc)
            if usvc.status == UsvcStatus.PROVISIONING:
                poll_cfg = (usvc.private_data or {}).get("_provisioning") or {}
                interval = int(poll_cfg.get("interval_sec") or 15)
                usvc.error = None
                await schedule_provision_poll(
                    self.s, usvc.id, utc_now() + timedelta(seconds=interval)
                )
            elif usvc.status == UsvcStatus.FAILED:
                raise RuntimeError(usvc.error or "issuer returned failed state")
            else:
                usvc.status = UsvcStatus.ACTIVE
                usvc.delivered_at = utc_now()
                usvc.error = None
                self._apply_default_expiry(usvc)
                await self._credit_referral(acc, service, usvc.price)
        except Exception as exc:  # noqa: BLE001 — любая ошибка доставки -> возврат
            usvc.status = UsvcStatus.FAILED
            usvc.error = str(exc)[:512]
            usvc.delivery_attempts += 1
            if refund_on_fail:
                priv = usvc.private_data or {}
                b_bonus = Decimal(priv.get("charged_bonus", "0"))
                b_balance = Decimal(priv.get("charged_balance", "0"))
                if b_bonus > 0 or b_balance > 0:
                    self._refund(acc, b_bonus, b_balance)
                else:
                    self._refund(acc, Decimal("0"), refund_on_fail)
                usvc.private_data = {
                    **priv,
                    "delivery_credit": {
                        "amount": str(refund_on_fail),
                        "bonus": str(b_bonus),
                        "balance": str(b_balance if (b_bonus > 0 or b_balance > 0) else refund_on_fail),
                        "reason": "instant_refund_on_fail",
                        "at": utc_now().isoformat(),
                    },
                }
        await self.s.flush()
        return usvc

    async def _credit_referral(
        self, acc, service: ServiceModel, amount: Decimal
    ) -> None:
        """Начислить реферальный бонус пригласившему (best-effort)."""
        from services.referral import ReferralMngr

        try:
            await ReferralMngr(self.s).credit(acc, service, amount)
        except Exception:  # noqa: BLE001 — реферальный бонус не влияет на выдачу
            log.exception(
                "referral credit failed (acc=%s, service=%s) — issuance not blocked",
                acc.id,
                service.id,
            )

    async def run_action(
        self,
        usvc: UserServicesModel,
        service: ServiceModel,
        acc,
        action: str,
    ) -> UserServicesModel:
        """Выполнить действие ЖЦ над выданной услугой.

        Для lua-услуг зовёт скрипт с ``ctx.action``; для нативных (ключ) — только
        меняет состояние (stop/delete/freeze), т.к. внешней интеграции нет.

        :arg usvc: выданная услуга.
        :arg service: эталонная услуга.
        :arg acc: аккаунт-владелец.
        :arg action: действие из :class:`enums.ServiceAction`.
        """
        if usvc.status == UsvcStatus.PROVISIONING and action not in (
            ServiceAction.POLL,
            ServiceAction.DELETE,
        ):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "service is currently provisioning",
            )
        issuer = get_issuer(service.delivery, self.s, self.bus, self.box, dispatcher=self.dispatcher)
        try:
            await issuer.run_action(usvc, service, acc, action)
        except NotImplementedError:
            if action in (ServiceAction.STOP, ServiceAction.DELETE):
                usvc.status = UsvcStatus.STOPPED
            elif action == ServiceAction.FREEZE:
                usvc.status = UsvcStatus.FROZEN
            elif action in (ServiceAction.START, ServiceAction.UNFREEZE):
                usvc.status = UsvcStatus.ACTIVE
            elif action == ServiceAction.RENEW:
                raise HTTPException(
                    status.HTTP_402_PAYMENT_REQUIRED,
                    "renewal requires a new paid order",
                )
        await self.s.flush()
        return usvc

    async def apply_renew(
        self,
        usvc: UserServicesModel,
        service: ServiceModel,
        acc,
        *,
        duration: int,
        target_config: dict | None = None,
        price: Decimal | None = None,
    ) -> UserServicesModel:
        """Применить оплаченное продление к существующей услуге и перепланировать истечение.

        Если передан ``target_config``:
        - для активной/остановленной услуги с будущим ``expires_at`` — сохраняет
          ``pending_order_config`` и планирует ``svc_apply_config`` на старый ``expires_at``;
        - для уже истёкшей услуги — применяет сразу через ``reconfigure``.
        """
        now = utc_now()
        is_future = (
            usvc.status in (UsvcStatus.ACTIVE, UsvcStatus.STOPPED)
            and usvc.expires_at is not None
            and usvc.expires_at > now
        )
        old_expires = usvc.expires_at
        if target_config is not None and is_future and getattr(usvc, "pending_order_config", None):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "another configuration change is already scheduled for the next period",
            )

        if is_future:
            new_expires = old_expires + timedelta(seconds=duration)
        else:
            new_expires = now + timedelta(seconds=duration)
            if usvc.status == UsvcStatus.EXPIRED:
                usvc.status = UsvcStatus.ACTIVE

        prev_expires = usvc.expires_at
        usvc.expires_at = new_expires
        usvc.duration = duration
        if price is not None and price >= Decimal("0"):
            usvc.price = price

        if target_config is not None:
            if is_future and old_expires is not None:
                usvc.pending_order_config = target_config
                usvc.pending_apply_at = old_expires
                await schedule_apply_config(self.s, usvc.id, old_expires)
            else:
                old_cfg = dict(usvc.order_config or {})
                usvc._reconfigure_ctx = {"old_config": old_cfg, "new_config": target_config}
                usvc.order_config = target_config
                usvc.pending_order_config = None
                usvc.pending_apply_at = None
                if service.delivery == Delivery.LUA:
                    try:
                        await self.run_action(usvc, service, acc, ServiceAction.RECONFIGURE)
                    except NotImplementedError:
                        pass

        if service.delivery == Delivery.LUA:
            try:
                await self.run_action(usvc, service, acc, ServiceAction.RENEW)
            except NotImplementedError:
                pass
            if usvc.expires_at == prev_expires:
                usvc.expires_at = new_expires

        if usvc.status in (UsvcStatus.ACTIVE, UsvcStatus.STOPPED) and usvc.expires_at is not None:
            await schedule_service_expire(self.s, usvc.id, usvc.expires_at)
            await self.schedule_auto_renew_if_enabled(usvc, service)
        await self.s.flush()
        return usvc

    async def schedule_auto_renew_if_enabled(
        self,
        usvc: UserServicesModel,
        service: ServiceModel,
    ) -> None:
        """Запланировать автопродление в scheduled_tasks, если оно включено и допустимо."""
        settings = dict(getattr(service, "settings", None) or {})
        if (
            not getattr(usvc, "auto_renew", False)
            or not settings.get("allow_auto_renew", False)
            or not settings.get("allow_early_renew", False)
            or usvc.status != UsvcStatus.ACTIVE
            or usvc.expires_at is None
        ):
            return
        now = utc_now()
        if usvc.expires_at <= now:
            return
        lead_sec = int(settings.get("auto_renew_lead_sec") or 86400)
        lead_sec = max(60, min(lead_sec, 86400 * 14))
        run_at = max(now + timedelta(seconds=60), usvc.expires_at - timedelta(seconds=lead_sec))
        await schedule_auto_renew(self.s, usvc.id, run_at)

    async def apply_upgrade(
        self,
        usvc: UserServicesModel,
        service: ServiceModel,
        acc,
        *,
        new_config: dict,
        new_price: Decimal,
    ) -> UserServicesModel:
        """Мгновенный апгрейд активной услуги (с поддержкой PROVISIONING + poll)."""
        old_cfg = dict(usvc.order_config or {})
        usvc._reconfigure_ctx = {"old_config": old_cfg, "new_config": new_config}
        usvc.order_config = new_config
        usvc.price = new_price
        usvc.pending_order_config = None
        usvc.pending_apply_at = None

        if service.delivery == Delivery.LUA:
            try:
                await self.run_action(usvc, service, acc, ServiceAction.UPGRADE)
            except NotImplementedError:
                pass
            if usvc.status == UsvcStatus.PROVISIONING:
                poll_cfg = (usvc.private_data or {}).get("_provisioning") or {}
                interval = int(poll_cfg.get("interval_sec") or 15)
                await schedule_provision_poll(
                    self.s, usvc.id, utc_now() + timedelta(seconds=interval)
                )
        await self.s.flush()
        return usvc

    async def expire(
        self, usvc: UserServicesModel, service: ServiceModel, acc
    ) -> UserServicesModel:
        """Обработать истечение услуги: остановить интеграцию и пометить EXPIRED."""
        try:
            await self.run_action(usvc, service, acc, ServiceAction.STOP)
        except Exception:  # noqa: BLE001 — истечение помечаем даже при сбое stop
            log.exception(
                "stop-on-expire failed (usvc=%s) — marking EXPIRED anyway", usvc.id
            )
        usvc.status = UsvcStatus.EXPIRED
        await self.s.flush()
        return usvc

    async def revoke(
        self, usvc: UserServicesModel, service: ServiceModel, acc
    ) -> UserServicesModel:
        """Откатить выданную услугу при рефанде платежа: остановить интеграцию
        (lua-скрипт или нативная выдача) и пометить ``CANCELLED``.

        Для цифрового ключа (``Delivery.KEY``) сам ключ не возвращается в
        свободный пул автоматически — он мог быть уже скопирован
        пользователем, повторная выдача другому небезопасна; при
        необходимости администратор вручную заменяет ключ.

        :arg usvc: выданная услуга, привязанная к возвращаемому платежу.
        :arg service: эталонная услуга.
        :arg acc: аккаунт-владелец.
        """
        if usvc.status == UsvcStatus.CANCELLED:
            return usvc
        try:
            await self.run_action(usvc, service, acc, ServiceAction.STOP)
        except Exception:  # noqa: BLE001 — откат помечаем даже при сбое stop
            log.exception(
                "stop-on-revoke failed (usvc=%s) — marking CANCELLED anyway", usvc.id
            )
        usvc.status = UsvcStatus.CANCELLED
        await self.s.flush()
        return usvc
