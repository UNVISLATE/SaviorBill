"""Платежи через провайдеров: инициализация, вебхук, перепроверка, возврат."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_CENT = Decimal("0.01")

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import AppConfig
from dependencies.db import get_db_session
from lua.deps import get_lua_bus_configured
from dependencies.sec import make_secbox
from dependencies.settings import SystemSettingsMngr, get_settings_mngr
from dependencies.triggers import get_dispatcher
from dependencies.usersvc import UserServicesMngr
from enums import (
    Delivery,
    OperationKind,
    OperationStatus,
    PayAction,
    PayStatus,
    PayTarget,
    ServiceAction,
    UsvcStatus,
)
from lifecycle.triggers import TriggerDispatcher, TriggerEvent
from models.payment_providers import PaymentProvidersModel, PaymentProvidersMngr
from models.promo_codes import PromoCodesModel
from models.promo_reservation import PromoReservationsModel
from models.promo_use import PromoUseModel
from models.service import ServiceModel
from models.system_scripts import SystemScriptsModel
from models.user import UserModel
from models.user_payments import UserPaymentsModel
from models.user_services import UserServicesModel
from lua.schemas import LuaRequest
from services.account import lock_account
from services.audit import audit
from services.fx import FxRates
from services.operations import (
    cancel_active_operations,
    create_operation,
    enqueue_operation_task,
)
from services.scheduler_outbox import (
    cancel_apply_config,
    cancel_auto_renew,
    cancel_promo_reservation_expire,
    cancel_service_expire,
    schedule_delivery,
    schedule_delivery_retry,
    schedule_payment_recheck,
    schedule_service_expire,
)
from lua.context import LuaRunner
from utils.datetime_utils import utc_now
from lua.bus import LuaBus
from security.sec.box import SecBox


class PayMngr:
    """Создание платежей и обработка событий платежа через скрипт провайдера."""

    def __init__(
        self,
        session: AsyncSession,
        bus: LuaBus,
        box: SecBox,
        dispatcher: TriggerDispatcher | None = None,
        fx: FxRates | None = None,
        cfg: AppConfig | None = None,
        recheck_after_sec: int | None = None,
    ) -> None:
        self.s = session
        self.bus = bus
        self.box = box
        self.runner = LuaRunner(bus)
        self.dispatcher = dispatcher
        self.fx = fx
        self.cfg = cfg
        self.recheck_after_sec = recheck_after_sec

    def _recheck_after_seconds(self) -> int:
        if self.recheck_after_sec is not None:
            return self.recheck_after_sec
        if self.cfg is None:
            raise RuntimeError("PayMngr requires config for payment rechecks")
        return self.cfg.BILLING_PAY_RECHECK_AFTER

    # --- доступ к провайдеру/секретам/скрипту ----------------------------
    async def _provider(
        self, slug: str, *, enabled: bool = True
    ) -> PaymentProvidersModel:
        stmt = select(PaymentProvidersModel).where(PaymentProvidersModel.slug == slug)
        if enabled:
            stmt = stmt.where(PaymentProvidersModel.enabled.is_(True))
        prov = await self.s.scalar(stmt)
        if prov is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "payment provider not found")
        return prov

    def _secrets(self, prov: PaymentProvidersModel) -> dict:
        """Расшифровать и распарсить JSON секретов провайдера."""
        if not prov.secrets_enc:
            return {}
        raw = self.box.open(prov.secrets_enc)
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            data = {}
        return data if isinstance(data, dict) else {}

    async def _script(
        self, prov: PaymentProvidersModel, action: str
    ) -> tuple[SystemScriptsModel, str, int, str | None]:
        """Получить action-driven скрипт провайдера (+ путь, версия и sha256).

        :arg prov: провайдер.
        :arg action: требуемое действие (см. :class:`enums.PayAction`).
        :raises HTTPException: скрипт не задан/недоступен/не поддерживает действие.
        :return: (модель скрипта, путь файла нужной версии, номер версии и
            sha256 именно этой версии — см. :func:`models.system_scripts.resolve_version`).
        """
        from models.system_scripts import resolve_version

        if not prov.script_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "provider has no payment script configured"
            )
        script = await self.s.get(SystemScriptsModel, prov.script_id)
        if script is None or not script.is_active:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "provider payment script is unavailable"
            )
        supported = script.actions or []
        if supported and action not in supported:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"provider script does not support action '{action}'",
            )
        filename, version, sha256 = await resolve_version(
            self.s, script, prov.script_version
        )
        return script, filename, version, sha256

    async def supports_action(self, provider_slug: str, action: str) -> bool:
        """Проверить, объявлено ли действие в активном скрипте провайдера."""
        prov = await self._provider(provider_slug, enabled=False)
        if not prov.script_id:
            return False
        script = await self.s.get(SystemScriptsModel, prov.script_id)
        if script is None or not script.is_active:
            return False
        supported = script.actions or []
        return not supported or action in supported

    # --- инициализация платежа -------------------------------------------
    async def create_pending(
        self,
        acc: UserModel,
        amount: Decimal,
        provider_slug: str,
        *,
        target: str = PayTarget.BALANCE,
        user_svc_id: int | None = None,
        currency: str | None = None,
        amount_in_payment_currency: bool = False,
    ) -> UserPaymentsModel:
        """Проверить провайдера/валюту/комиссию и создать платёж ``pending``.

        Сеть/Lua здесь не вызываются: ссылка оплаты и ``external_id`` будут
        заполнены фоновым обработчиком ``payment.create``.
        """
        if amount is None or amount <= Decimal("0"):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "payment amount must be greater than zero"
            )
        prov = await self._provider(provider_slug)
        _script, _filename, script_version, _sha = await self._script(
            prov, PayAction.CREATE
        )

        base_currency = (await self.fx.base_currency()) if self.fx else "RUB"
        prov_currencies = [prov.currency] + [
            c for c in (getattr(prov, "currencies", []) or []) if c != prov.currency
        ]

        if currency:
            requested = currency.strip().upper()
            if requested not in [c.upper() for c in prov_currencies]:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"currency '{currency}' is not supported by provider '{prov.slug}'",
                )
            chosen_currency = requested
        else:
            chosen_currency = None
            for cand in prov_currencies:
                cand_upper = cand.upper()
                if cand_upper == base_currency:
                    chosen_currency = cand_upper
                    break
                if self.fx:
                    try:
                        await self.fx.rate_to_base(cand_upper)
                        chosen_currency = cand_upper
                        break
                    except Exception:
                        continue
            if chosen_currency is None:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"no exchange rate available for provider '{prov.slug}' currencies",
                )

        if chosen_currency == base_currency:
            base_amount = amount.quantize(_CENT, rounding=ROUND_HALF_UP)
            pay_amount = base_amount
            fx_rate = Decimal(1)
        else:
            if self.fx is None:
                raise HTTPException(
                    status.HTTP_500_INTERNAL_SERVER_ERROR, "FX service is unavailable"
                )
            try:
                if amount_in_payment_currency and target == PayTarget.BALANCE:
                    base_amount, fx_rate, _ = await self.fx.to_base(
                        amount, chosen_currency
                    )
                    if base_amount <= Decimal("0"):
                        raise HTTPException(
                            status.HTTP_400_BAD_REQUEST,
                            "converted balance amount must be greater than zero",
                        )
                    pay_amount = amount.quantize(_CENT, rounding=ROUND_HALF_UP)
                else:
                    base_amount = amount
                    pay_amount, fx_rate = await self.fx.from_base(
                        amount, chosen_currency
                    )
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, f"currency conversion failed: {exc}"
                )

        if getattr(prov, "fee_enabled", False) and getattr(prov, "add_fee_to_amount", True):
            fee_p = Decimal(str(getattr(prov, "fee_percent", 0) or 0))
            if fee_p > Decimal("0"):
                pay_amount = pay_amount * (Decimal("1") + fee_p / Decimal("100"))
                pay_amount = pay_amount.quantize(_CENT, rounding=ROUND_HALF_UP)

        payment = UserPaymentsModel(
            account_id=acc.id,
            provider=prov.slug,
            amount=pay_amount,
            currency=chosen_currency,
            base_amount=base_amount,
            base_currency=base_currency,
            fx_rate=fx_rate,
            status=PayStatus.PENDING,
            target=target,
            user_svc_id=user_svc_id,
            lua_script_version=script_version,
        )
        self.s.add(payment)
        await self.s.flush()
        return payment

    async def create(
        self,
        acc: UserModel,
        amount: Decimal,
        provider_slug: str,
        *,
        target: str = PayTarget.BALANCE,
        user_svc_id: int | None = None,
        currency: str | None = None,
        amount_in_payment_currency: bool = False,
        return_url: str | None = None,
    ) -> UserPaymentsModel:
        """Создать платёж и сразу выполнить Lua ``create`` (legacy/синхронный путь)."""
        payment = await self.create_pending(
            acc,
            amount,
            provider_slug,
            target=target,
            user_svc_id=user_svc_id,
            currency=currency,
            amount_in_payment_currency=amount_in_payment_currency,
        )
        prov = await self._provider(provider_slug)
        script, filename, script_version, script_sha256 = await self._script(
            prov, PayAction.CREATE
        )
        secrets = self._secrets(prov)
        try:
            res = await self.runner.run_payment(
                script,
                PayAction.CREATE,
                acc,
                payment,
                prov,
                secrets,
                return_url=return_url,
                filename=filename,
                version=script_version,
                requested_version=prov.script_version,
                script_sha256=script_sha256,
            )
            pub = dict(res.get("public") or {})
            priv = dict(res.get("private") or {})
            pay_url = pub.get("pay_url") or pub.get("payment_url") or pub.get("url")
            if pay_url and "pay_url" not in pub:
                pub["pay_url"] = str(pay_url)
            payment.public_data = pub
            payment.private_data = priv
            payment.external_id = priv.get("external_id")
        except Exception as exc:  # noqa: BLE001
            payment.status = PayStatus.FAILED
            payment.private_data = {"error": str(exc)[:512]}
            await self.s.flush()
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                f"payment provider failed to create payment: {str(exc)[:256]}",
            ) from exc

        if payment.status == PayStatus.PENDING and not payment.payment_url:
            payment.status = PayStatus.FAILED
            payment.private_data = {
                **(payment.private_data or {}),
                "error": "provider returned no payment URL",
            }
            await self.s.flush()
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                "payment provider did not return a payment URL",
            )

        if payment.status == PayStatus.PENDING:
            await schedule_payment_recheck(
                self.s, payment.id, utc_now() + timedelta(seconds=self._recheck_after_seconds())
            )
        await self.s.flush()
        return payment

    # --- обработка вебхука -------------------------------------------------
    async def callback(
        self, provider_slug: str, request: LuaRequest
    ) -> UserPaymentsModel:
        """Обработать входящий вебхук провайдера (доверенный сервер-сервер).

        Скрипт сам проверяет подпись/ключ и возвращает результат в ``private``;
        мы полагаемся на его ответ без самостоятельной перепроверки апстрима.

        :arg provider_slug: slug провайдера из пути колбэка (статичный URL).
        :arg request: данные входящего запроса (метод/ip/заголовки/query/тело).
        :return: обновлённый платёж.
        """
        prov = await self._provider(provider_slug)
        script, filename, script_version, script_sha256 = await self._script(
            prov, PayAction.CALLBACK
        )
        secrets = self._secrets(prov)
        await self.s.commit()
        res = await self.runner.run_payment(
            script,
            PayAction.CALLBACK,
            _blank_account(),
            _blank_payment(prov.slug),
            prov,
            secrets,
            request=request,
            filename=filename,
            version=script_version,
            requested_version=prov.script_version,
            script_sha256=script_sha256,
        )
        # Закрываем read-транзакцию до вызова LuaWorker: сеть не должна
        # удерживать соединение/локи БД.
        priv = res.get("private") or {}

        if not priv.get("ok"):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, "callback verification failed"
            )

        # Блокируем строку платежа на время мутации: сеть/скрипт уже
        # отработали выше без удержания лока, а сам commit/settle идёт под
        # ним — исключает гонку с параллельным recheck/refund/повторным
        # вебхуком одного и того же платежа.
        payment = await self._locate(priv, provider_slug, for_update=True)
        if payment is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "payment not found")
        payment._just_transitioned = False
        transitioned = False
        if payment.status == PayStatus.REFUNDING:
            if priv.get("refunded"):
                await self._apply_refund(payment, priv)
                transitioned = True
            else:
                return payment
        elif payment.status == PayStatus.REFUNDED:
            return payment  # идемпотентность
        elif payment.status == PayStatus.PAID:
            if priv.get("refunded"):
                await self._apply_refund(payment, priv)
                transitioned = True
            elif (
                payment.target in (PayTarget.SERVICE, PayTarget.RENEW, PayTarget.UPGRADE)
                and (payment.private_data or {}).get("fulfilled_payment_id")
                != payment.id
            ):
                # PAID успел закоммититься, а финальный commit выдачи — нет.
                await self._resume_fulfillment(payment)
                transitioned = True
            else:
                return payment  # идемпотентность
        elif priv.get("paid"):
            await self._settle(payment, priv, commit=False)
            transitioned = payment.status in (PayStatus.PAID, PayStatus.REVIEW)
        elif priv.get("failed"):
            payment.status = PayStatus.FAILED
            await self._release_promo_reservation(payment)
            await self._fire_payment_trigger(payment, TriggerEvent.PAYMENT_FAILED)
            transitioned = True
        elif priv.get("cancelled"):
            payment.status = PayStatus.CANCELLED
            await self._release_promo_reservation(payment)
            await self._fire_payment_trigger(payment, TriggerEvent.PAYMENT_CANCELLED)
            transitioned = True

        if res.get("public"):
            payment.public_data = {**(payment.public_data or {}), **res["public"]}
        payment.private_data = {**(payment.private_data or {}), **priv}
        payment.lua_script_version = script_version

        await self.s.flush()
        payment._just_transitioned = transitioned
        return payment

    async def recheck(self, payment: UserPaymentsModel) -> UserPaymentsModel:
        """Перепроверить статус платежа у провайдера (action=check).

        В отличие от вебхука, инициируем сверку сами: скрипт по ``action=check``
        обращается к API провайдера. Успех → ``_settle``; явный отказ →
        ``failed``; неопределённость → платёж остаётся ``pending``.

        :arg payment: платёж для перепроверки.
        :return: обновлённый платёж.
        """
        if payment.status in (
            PayStatus.PAID,
            PayStatus.FAILED,
            PayStatus.REFUNDED,
            PayStatus.REFUNDING,
            PayStatus.REVIEW,
            PayStatus.CANCELLED,
        ):
            return payment
        prov = await self._provider(payment.provider, enabled=False)
        script, filename, script_version, script_sha256 = await self._script(
            prov, PayAction.CHECK
        )
        acc = await self.s.get(UserModel, payment.account_id)

        res = await self.runner.run_payment(
            script,
            PayAction.CHECK,
            acc,
            payment,
            prov,
            self._secrets(prov),
            filename=filename,
            version=script_version,
            requested_version=prov.script_version,
            script_sha256=script_sha256,
        )
        priv = res.get("private") or {}
        if priv.get("ok"):
            if priv.get("paid"):
                priv["check_result"] = "paid"
            elif priv.get("failed"):
                priv["check_result"] = "failed"
            elif priv.get("cancelled"):
                priv["check_result"] = "cancelled"
            else:
                priv["check_result"] = "unpaid"
        else:
            priv["check_result"] = "unknown"

        # Перечитываем и блокируем платёж перед мутацией: пока мы ждали
        # ответ скрипта (сеть), его мог обработать параллельный
        # callback/recheck/refund.
        payment = await self.s.get(UserPaymentsModel, payment.id, populate_existing=True, with_for_update=True)
        if payment.status in (
            PayStatus.PAID,
            PayStatus.FAILED,
            PayStatus.REFUNDED,
            PayStatus.REFUNDING,
            PayStatus.REVIEW,
            PayStatus.CANCELLED,
        ):
            return payment

        if priv.get("ok") and priv.get("paid"):
            await self._settle(payment, priv, commit=False)
        elif priv.get("ok") and priv.get("failed"):
            payment.status = PayStatus.FAILED
            await self._release_promo_reservation(payment)
            await self._fire_payment_trigger(payment, TriggerEvent.PAYMENT_FAILED)
        elif priv.get("ok") and priv.get("cancelled"):
            payment.status = PayStatus.CANCELLED
            await self._release_promo_reservation(payment)
            await self._fire_payment_trigger(payment, TriggerEvent.PAYMENT_CANCELLED)

        if res.get("public"):
            payment.public_data = {**(payment.public_data or {}), **res["public"]}
        payment.private_data = {**(payment.private_data or {}), **priv}
        payment.lua_script_version = script_version
        if payment.status == PayStatus.PENDING:
            await schedule_payment_recheck(
                self.s, payment.id, utc_now() + timedelta(seconds=self._recheck_after_seconds())
            )
        await self.s.flush()
        return payment

    async def cancel_unpaid(self, payment: UserPaymentsModel) -> UserPaymentsModel:
        """Закрыть счёт, который провайдер явно подтвердил как неоплаченный."""
        payment.status = PayStatus.CANCELLED
        payment.private_data = {
            **(payment.private_data or {}),
            "close_reason": "unpaid_after_rechecks",
        }
        await self._release_promo_reservation(payment)
        await self._cancel_unpaid_order(payment)
        await self._fire_payment_trigger(payment, TriggerEvent.PAYMENT_CANCELLED)
        await self.s.flush()
        return payment

    async def _cancel_unpaid_order(self, payment: UserPaymentsModel) -> None:
        """Отменить незавершённый заказ и освободить его резерв ключа."""
        if payment.target != PayTarget.SERVICE or payment.user_svc_id is None:
            return
        usvc = await self.s.get(
            UserServicesModel, payment.user_svc_id, populate_existing=True, with_for_update=True
        )
        if usvc is None or usvc.status not in (UsvcStatus.PENDING, UsvcStatus.FAILED):
            return
        usvc.status = UsvcStatus.CANCELLED
        usvc.error = "payment_unpaid"
        await cancel_active_operations(
            self.s,
            target_type="user_service",
            target_id=usvc.id,
            error_code="payment_unpaid",
        )
        from models.service_keys import ServiceKeysMngr
        from services.key_stock import schedule_stock_invalidation

        affected = await ServiceKeysMngr(self.s, self.box).release_for_order(usvc.id)
        vk = getattr(self.bus, "vk", None)
        for service_id, pool_key in affected:
            schedule_stock_invalidation(self.s, vk, service_id, pool_key)

    async def claim_refund(
        self, payment_id: int, *, allow_review: bool = False
    ) -> UserPaymentsModel | None:
        """Атомарно занять платёж под возврат.

        ``allow_review`` разрешает ручной возврат из ``REVIEW`` после решения
        администратора; обычный клиентский/фоновый refund работает только из
        ``PAID``.
        """
        allowed = (PayStatus.PAID, PayStatus.REVIEW) if allow_review else (PayStatus.PAID,)
        res = await self.s.execute(
            update(UserPaymentsModel)
            .where(
                UserPaymentsModel.id == payment_id,
                UserPaymentsModel.status.in_(allowed),
            )
            .values(status=PayStatus.REFUNDING)
            .returning(UserPaymentsModel)
        )
        return res.scalar_one_or_none()

    async def refund(
        self, payment: UserPaymentsModel, *, allow_review: bool = False
    ) -> UserPaymentsModel:
        """Вернуть средства по платежу (action=refund).

        :arg payment: оплаченный платёж для возврата.
        :return: обновлённый платёж.
        """
        if payment.status != PayStatus.REFUNDING:
            if payment.status == PayStatus.PAID or (
                allow_review and payment.status == PayStatus.REVIEW
            ):
                claimed = await self.claim_refund(
                    payment.id, allow_review=allow_review
                )
                if claimed is None:
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        "refund is not possible or already in progress",
                    )
                payment = claimed
            else:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "refund is only possible for a paid payment",
                )
        prov = await self._provider(payment.provider, enabled=False)
        script, filename, script_version, script_sha256 = await self._script(
            prov, PayAction.REFUND
        )
        acc = await self.s.get(UserModel, payment.account_id)

        try:
            res = await self.runner.run_payment(
                script,
                PayAction.REFUND,
                acc,
                payment,
                prov,
                self._secrets(prov),
                filename=filename,
                version=script_version,
                requested_version=prov.script_version,
                script_sha256=script_sha256,
            )
        except Exception as exc:
            # Не возвращаем PAID: провайдер мог выполнить возврат, но не ответить или упасть по таймауту.
            # Оставляем REFUNDING до ручной сверки или refund-callback.
            await audit(
                self.s,
                action="payment.refund_unconfirmed",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={"provider": payment.provider},
            )
            from models.admin_tasks import AdminTasksMngr

            await AdminTasksMngr(self.s, vk=(self.bus.vk if self.bus else None)).open(
                task_type="payment_refunding",
                ref_type="payment",
                ref_id=payment.id,
                severity="critical",
                required_perm="purchases.refund",
                payload={"provider": payment.provider},
                last_error=str(exc)[:512],
            )
            raise

        priv = res.get("private") or {}

        # Как и в recheck — блокируем и перечитываем статус перед мутацией
        # (сеть к провайдеру уже отработала без удержания лока).
        payment = await self.s.get(UserPaymentsModel, payment.id, populate_existing=True, with_for_update=True)
        if payment.status != PayStatus.REFUNDING:
            return payment  # уже обработан конкурентным запросом — идемпотентно

        if priv.get("ok") and priv.get("refunded"):
            await self._apply_refund(payment, priv)
        elif priv.get("ok") is False or (priv.get("failed") and not priv.get("refunded")):
            payment.status = PayStatus.PAID
            await audit(
                self.s,
                action="payment.refund_rejected",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={"provider": payment.provider, "reason": priv.get("error", "provider rejected refund")},
            )

        if res.get("public"):
            payment.public_data = {**(payment.public_data or {}), **res["public"]}
        payment.private_data = {**(payment.private_data or {}), **priv}
        payment.lua_script_version = script_version
        if payment.status == PayStatus.PENDING:
            await schedule_payment_recheck(
                self.s, payment.id, utc_now() + timedelta(seconds=self._recheck_after_seconds())
            )
        await self.s.flush()
        return payment

    async def _fire_payment_trigger(self, payment: UserPaymentsModel, event) -> None:
        from services.trigger_events import enqueue_trigger_event

        acc = await self.s.get(UserModel, payment.account_id)
        base = {
            "user": {
                "id": getattr(acc, "id", None),
                "login": getattr(acc, "login", None),
                "email": getattr(acc, "email", None),
            },
            "payment": {
                "id": payment.id,
                "amount": str(payment.amount),
                "currency": payment.currency,
                "target": payment.target,
                "status": payment.status,
            },
        }
        event_name = str(event)
        await enqueue_trigger_event(
            self.s,
            event_name,
            base,
            event_id=f"payment:{payment.id}:{event_name}",
        )

    async def _rollback_promo(
        self,
        payment: UserPaymentsModel,
        usvc: UserServicesModel,
        promo_id: int | None = None,
    ) -> None:
        """Снять использование промокода при возврате платежа."""
        if promo_id is None:
            for meta_key in ("renew", "upgrade"):
                meta = (payment.private_data or {}).get(meta_key) or {}
                if meta.get("promocode_id"):
                    promo_id = int(meta["promocode_id"])
                    break
        if promo_id is None:
            raw = (usvc.private_data or {}).get("promocode_id")
            promo_id = int(raw) if raw is not None else None
        if promo_id is None:
            return

        promo = await self.s.scalar(
            select(PromoCodesModel)
            .where(PromoCodesModel.id == promo_id)
            .with_for_update()
        )
        reservation = await self.s.scalar(
            select(PromoReservationsModel).where(
                PromoReservationsModel.promocode_id == promo_id,
                PromoReservationsModel.order_id == usvc.id,
            )
        )
        use = await self.s.scalar(
            select(PromoUseModel).where(
                PromoUseModel.promocode_id == promo_id,
                PromoUseModel.order_id == usvc.id,
            )
        )
        if use is None and reservation is None:
            return
        released = 0
        if use is not None:
            await self.s.delete(use)
            released += 1
        if reservation is not None:
            await self.s.delete(reservation)
            await cancel_promo_reservation_expire(self.s, reservation.id)
            released += 1
        if promo is not None and (promo.used_count or 0) > 0:
            promo.used_count = max(0, promo.used_count - released)
        await audit(
            self.s,
            action="payment.refund_promo_reverted",
            target_type="payment",
            target_id=payment.id,
            result="ok",
            meta={"promocode_id": promo_id, "order_id": usvc.id},
        )

    async def _release_promo_reservation(
        self, payment: UserPaymentsModel
    ) -> None:
        """Освободить неиспользованный резерв при fail/cancel счёта."""
        if payment.user_svc_id is None:
            return
        usvc = await self.s.get(UserServicesModel, payment.user_svc_id)
        if usvc is None:
            return
        promo_id: int | None = None
        for meta_key in ("renew", "upgrade"):
            meta = (payment.private_data or {}).get(meta_key) or {}
            if meta.get("promocode_id"):
                promo_id = int(meta["promocode_id"])
                break
        if promo_id is None:
            raw = (usvc.private_data or {}).get("promocode_id")
            promo_id = int(raw) if raw is not None else None
        if promo_id is None:
            return
        promo = await self.s.scalar(
            select(PromoCodesModel)
            .where(PromoCodesModel.id == promo_id)
            .with_for_update()
        )
        reservation = await self.s.scalar(
            select(PromoReservationsModel).where(
                PromoReservationsModel.promocode_id == promo_id,
                PromoReservationsModel.order_id == usvc.id,
            )
        )
        if reservation is None:
            return
        await self.s.delete(reservation)
        await cancel_promo_reservation_expire(self.s, reservation.id)
        if promo is not None and (promo.used_count or 0) > 0:
            promo.used_count -= 1
        await audit(
            self.s,
            action="payment.promo_reservation_released",
            target_type="payment",
            target_id=payment.id,
            result="ok",
            meta={"promocode_id": promo_id, "order_id": usvc.id},
        )

    async def _apply_refund(self, payment: UserPaymentsModel, priv: dict) -> None:
        """Применить рефанд: пометить ``REFUNDED``, откатить услугу/ключ и
        списать баланс в пределах суммы этого платежа.

        Рефанд не поддерживает частичные суммы — либо весь платёж возвращён,
        либо нет. Но откат выданного по нему (услуга/ключ/баланс) — не
        "партиальный рефанд", а обязательное следствие возврата денег за
        этот конкретный платёж.

        :arg payment: платёж, для которого провайдер подтвердил возврат.
        :arg priv: приватные данные ответа скрипта (для дальнейшего merge).
        """
        if payment.status == PayStatus.REFUNDED:
            return
        payment.status = PayStatus.REFUNDED

        if payment.target == PayTarget.SERVICE and payment.user_svc_id:
            acc = await lock_account(self.s, payment.account_id)
            usvc = await self.s.scalar(
                select(UserServicesModel)
                .where(UserServicesModel.id == payment.user_svc_id)
                .with_for_update()
            )
            if usvc is not None:
                await cancel_active_operations(
                    self.s,
                    target_type="user_service",
                    target_id=usvc.id,
                    error_code="payment_refunded",
                )
                service = await self.s.get(ServiceModel, usvc.service_id)
                if service is not None and acc is not None:
                    credit = (usvc.private_data or {}).get("delivery_credit") or {}
                    if credit:
                        bonus = Decimal(str(credit.get("bonus", "0")))
                        balance = Decimal(str(credit.get("balance", credit.get("amount", "0"))))
                        deduct_bonus = Decimal("0")
                        if bonus > 0 and hasattr(acc, "bonus_balance"):
                            deduct_bonus = min(acc.bonus_balance, bonus)
                            acc.bonus_balance -= deduct_bonus
                        deduct_balance = min(acc.balance, balance)
                        acc.balance -= deduct_balance
                        shortfall = (bonus + balance) - (deduct_bonus + deduct_balance)
                        payment.private_data = {
                            **(payment.private_data or {}),
                            "refund": {
                                "delivery_credit_reversed": str(deduct_bonus + deduct_balance),
                                "shortfall": str(shortfall),
                            },
                        }
                    if service.delivery == Delivery.LUA and usvc.status != UsvcStatus.CANCELLED:
                        await self._enqueue_refund_service_operation(
                            OperationKind.SERVICE_ACTION,
                            usvc,
                            {
                                "action": ServiceAction.STOP,
                                "post_status": UsvcStatus.CANCELLED,
                                "source": "refund",
                                "payment_id": payment.id,
                            },
                        )
                    if usvc.status != UsvcStatus.CANCELLED:
                        usvc.status = UsvcStatus.CANCELLED
                    await self._rollback_promo(payment, usvc)
                    await cancel_service_expire(self.s, usvc.id)
                    await cancel_auto_renew(self.s, usvc.id)
                    await cancel_apply_config(self.s, usvc.id)
        elif payment.target == PayTarget.RENEW and payment.user_svc_id:
            acc = await lock_account(self.s, payment.account_id)
            usvc = await self.s.scalar(
                select(UserServicesModel)
                .where(UserServicesModel.id == payment.user_svc_id)
                .with_for_update()
            )
            renew_meta = (payment.private_data or {}).get("renew") or {}
            period = int(renew_meta.get("period") or 0)
            if usvc is not None and period > 0 and usvc.expires_at is not None:
                usvc.expires_at = usvc.expires_at - timedelta(seconds=period)
                service = await self.s.get(ServiceModel, usvc.service_id)
                if usvc.expires_at <= utc_now():
                    if (
                        service is not None
                        and acc is not None
                        and service.delivery == Delivery.LUA
                        and usvc.status not in (UsvcStatus.EXPIRED, UsvcStatus.CANCELLED)
                    ):
                        await self._enqueue_refund_service_operation(
                            OperationKind.SERVICE_ACTION,
                            usvc,
                            {
                                "action": ServiceAction.STOP,
                                "post_status": UsvcStatus.EXPIRED,
                                "source": "refund",
                                "payment_id": payment.id,
                            },
                        )
                    usvc.status = UsvcStatus.EXPIRED
                    await cancel_service_expire(self.s, usvc.id)
                    await cancel_auto_renew(self.s, usvc.id)
                else:
                    await schedule_service_expire(self.s, usvc.id, usvc.expires_at)
            if usvc is not None:
                await self._rollback_promo(payment, usvc, renew_meta.get("promocode_id"))
        elif payment.target == PayTarget.UPGRADE and payment.user_svc_id:
            acc = await lock_account(self.s, payment.account_id)
            usvc = await self.s.scalar(
                select(UserServicesModel)
                .where(UserServicesModel.id == payment.user_svc_id)
                .with_for_update()
            )
            if usvc is not None:
                up_meta = (payment.private_data or {}).get("upgrade") or {}
                old_cfg = up_meta.get("old_config")
                old_price_raw = up_meta.get("old_price")
                old_price = (
                    Decimal(str(old_price_raw))
                    if old_price_raw not in (None, "")
                    else usvc.price
                )
                service = await self.s.get(ServiceModel, usvc.service_id)
                if service is not None and isinstance(old_cfg, dict):
                    scheduled = await self._enqueue_refund_service_operation(
                        OperationKind.SERVICE_UPGRADE,
                        usvc,
                        {
                            "source": "refund",
                            "payment_id": payment.id,
                            "new_config": old_cfg,
                            "new_price": str(old_price),
                            "old_config": dict(usvc.order_config or {}),
                            "old_price": str(usvc.price),
                            "promocode_id": up_meta.get("promocode_id"),
                        },
                    )
                    if not scheduled:
                        usvc.order_config = old_cfg
                        usvc.price = old_price
                else:
                    usvc.price = old_price
                await self._rollback_promo(payment, usvc, up_meta.get("promocode_id"))
        elif payment.target == PayTarget.BALANCE:
            acc = await lock_account(self.s, payment.account_id)
            if acc is not None:
                # Списываем ровно то, что было зачислено (с учётом конвертации),
                # не больше остатка на балансе — старые/чужие средства не
                # трогаем и в минус не уходим.
                credited = payment.base_amount if payment.base_amount is not None else payment.amount
                deduct = min(acc.balance, credited)
                acc.balance -= deduct
                shortfall = credited - deduct
                payment.private_data = {
                    **(payment.private_data or {}),
                    "refund": {
                        "deducted": str(deduct),
                        "shortfall": str(shortfall),
                    },
                }
                if shortfall > 0:
                    # Часть суммы уже потрачена — списать в минус не можем,
                    # оставляем след для ручного разбора саппортом.
                    await audit(
                        self.s,
                        action="payment_refund_shortfall",
                        target_type="payment",
                        target_id=payment.id,
                        result="warn",
                        meta={
                            "amount": str(credited),
                            "deducted": str(deduct),
                            "shortfall": str(shortfall),
                            "account_id": payment.account_id,
                        },
                    )
        else:
            # Service/renew/upgrade без привязки к услуге: это не пополнение
            # баланса, поэтому ничего не списываем; фиксируем только возврат.
            await audit(
                self.s,
                action="payment.refund_missing_service",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={
                    "target": str(payment.target),
                    "user_svc_id": payment.user_svc_id,
                },
            )

        await self.s.flush()
        from services.trigger_events import enqueue_trigger_event

        await enqueue_trigger_event(
            self.s,
            str(TriggerEvent.PAYMENT_REFUNDED),
            {
                "payment": {
                    "id": payment.id,
                    "account_id": payment.account_id,
                    "amount": str(payment.amount),
                    "target": payment.target,
                }
            },
            event_id=f"payment:{payment.id}:refunded",
        )

    async def _locate(
        self, priv: dict, provider_slug: str, *, for_update: bool = False
    ) -> UserPaymentsModel | None:
        """Найти платёж по payment_id или external_id из ответа скрипта."""
        pid = priv.get("payment_id")
        if pid is not None:
            try:
                pay = await self.s.get(
                    UserPaymentsModel,
                    int(pid),
                    with_for_update=for_update,
                    populate_existing=for_update,
                )
            except (TypeError, ValueError):
                return None
            if pay is None or pay.provider != provider_slug:
                await audit(
                    self.s,
                    action="payment.callback_provider_mismatch",
                    target_type="payment",
                    target_id=int(pid),
                    result="warn",
                    meta={
                        "expected_provider": provider_slug,
                        "actual_provider": getattr(pay, "provider", None),
                    },
                )
                return None
            return pay
        ext = priv.get("external_id")
        if ext:
            stmt = select(UserPaymentsModel).where(
                UserPaymentsModel.provider == provider_slug,
                UserPaymentsModel.external_id == str(ext),
            )
            if for_update:
                stmt = stmt.with_for_update()
            return await self.s.scalar(stmt)
        return None

    async def _settlement_policy(self, key: str, default: str) -> str:
        """Прочитать политику settlement из настроек с безопасным default."""
        settings = getattr(getattr(self, "fx", None), "settings", None)
        if settings is None:
            return default
        value = await settings.get(key, default)
        normalized = str(value or default).strip().lower()
        return normalized if normalized in {"balance", "review", "refund"} else default

    async def _handle_missing_service(
        self,
        payment: UserPaymentsModel,
        acc: UserModel | None,
        credited: Decimal,
        *,
        reason: str,
    ) -> None:
        """Разрешить подтверждённый платёж без доступной услуги.

        ``refund`` пока переводит платёж в ``REVIEW`` с явным маркером:
        фактический provider-refund выполняет операционная очередь, чтобы не
        держать транзакцию и блокировку платежа на время сетевого вызова.
        """
        policy = await self._settlement_policy(
            "billing.settlement.missing_service_policy", "balance"
        )
        if policy == "refund":
            fallback = await self._settlement_policy(
                "billing.settlement.refund_fallback", "balance"
            )
            payment.status = PayStatus.REVIEW
            payment.paid_at = None
            payment.private_data = {
                **(payment.private_data or {}),
                "review_reason": "service_missing_refund_required",
                "missing_service_reason": reason,
                "refund_fallback": fallback,
            }
            await audit(
                self.s,
                action="payment.missing_service_refund_required",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={
                    "reason": reason,
                    "user_svc_id": payment.user_svc_id,
                    "amount": str(credited),
                    "fallback": fallback,
                },
            )
            from models.admin_tasks import AdminTasksMngr

            await AdminTasksMngr(self.s, vk=(self.bus.vk if self.bus else None)).open(
                task_type="payment_refund_required",
                ref_type="payment",
                ref_id=payment.id,
                severity="critical",
                required_perm="purchases.refund",
                payload={
                    "reason": reason,
                    "amount": str(credited),
                    "fallback": fallback,
                },
            )
            return

        if policy == "review":
            payment.status = PayStatus.REVIEW
            payment.paid_at = None
            payment.private_data = {
                **(payment.private_data or {}),
                "review_reason": "service_missing",
                "missing_service_reason": reason,
            }
            await audit(
                self.s,
                action="payment.missing_service_review",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={
                    "reason": reason,
                    "user_svc_id": payment.user_svc_id,
                    "amount": str(credited),
                },
            )
            from models.admin_tasks import AdminTasksMngr

            await AdminTasksMngr(self.s, vk=(self.bus.vk if self.bus else None)).open(
                task_type="payment_review",
                ref_type="payment",
                ref_id=payment.id,
                severity="critical",
                required_perm="purchases.refund",
                payload={"reason": reason, "amount": str(credited)},
            )
            return

        acc = await lock_account(self.s, payment.account_id) or acc
        if acc is not None:
            acc.balance += credited
        payment.private_data = {
            **(payment.private_data or {}),
            "settlement_credit": {
                "amount": str(credited),
                "reason": reason,
                "at": utc_now().isoformat(),
            },
        }
        await audit(
            self.s,
            action="payment.missing_service_credited",
            target_type="payment",
            target_id=payment.id,
            result="warn",
            meta={
                "reason": reason,
                "user_svc_id": payment.user_svc_id,
                "amount": str(credited),
            },
        )

    async def _queue_payment_review(
        self, payment: UserPaymentsModel, reason: str
    ) -> None:
        """Поставить REVIEW-платёж в операционную очередь админки."""
        from models.admin_tasks import AdminTasksMngr

        private = getattr(payment, "private_data", None) or {}
        raw_error = (
            private.get("check_error")
            or private.get("fulfillment_error")
            or private.get("refund_error")
            or private.get("provider_error")
        )
        await AdminTasksMngr(self.s, vk=(self.bus.vk if self.bus else None)).open(
            task_type="payment_review",
            ref_type="payment",
            ref_id=payment.id,
            severity="critical",
            required_perm="purchases.review",
            payload={"reason": reason},
            last_error=str(raw_error)[:512] if raw_error else None,
        )

    async def _enqueue_refund_service_operation(
        self,
        kind: str,
        usvc: UserServicesModel,
        request_payload: dict,
    ) -> bool:
        try:
            op, created = await create_operation(
                self.s,
                account_id=usvc.account_id,
                actor_id=None,
                kind=kind,
                target_type="user_service",
                target_id=usvc.id,
                request_payload=request_payload,
            )
        except HTTPException as exc:
            if exc.status_code == status.HTTP_409_CONFLICT:
                await audit(
                    self.s,
                    action="service.refund_operation_conflict",
                    target_type="user_service",
                    target_id=usvc.id,
                    result="warn",
                    meta={"kind": kind, "reason": str(exc.detail)[:256]},
                )
                return False
            raise
        if created:
            await enqueue_operation_task(
                self.s, op, payload={"user_svc_id": usvc.id}
            )
        return True

    async def refund_to_balance(
        self, payment_id: int, *, actor_id: int, commit: bool = True
    ) -> UserPaymentsModel:
        """Ручной возврат на внутренний баланс без вызова провайдера.

        Разрешён только для SERVICE-платежей, по которым услуга ещё не
        активна/не в провижининге: иначе сначала нужно отозвать услугу через
        провайдерский refund. Повторное зачисление уже компенсированного
        платежа запрещено.
        """
        payment = await self.s.get(
            UserPaymentsModel, payment_id, populate_existing=True, with_for_update=True
        )
        if payment is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "payment not found")
        if payment.status not in (PayStatus.PAID, PayStatus.REVIEW):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "balance refund is only possible for paid/review payments",
            )
        if payment.target != PayTarget.SERVICE:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "balance refund is only supported for service payments",
            )
        if (payment.private_data or {}).get("settlement_credit"):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "payment was already credited to balance",
            )

        usvc = None
        if payment.user_svc_id:
            usvc = await self.s.get(
                UserServicesModel, payment.user_svc_id, populate_existing=True, with_for_update=True
            )
            if usvc is not None and usvc.status in (
                UsvcStatus.ACTIVE,
                UsvcStatus.PROVISIONING,
            ):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "active service must be refunded through the provider",
                )

        acc = await lock_account(self.s, payment.account_id)
        if acc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
        credited = (
            payment.base_amount
            if payment.base_amount is not None
            else payment.amount
        )
        acc.balance += credited

        if usvc is not None and usvc.status not in (
            UsvcStatus.CANCELLED,
            UsvcStatus.EXPIRED,
        ):
            usvc.status = UsvcStatus.CANCELLED
            await cancel_active_operations(
                self.s,
                target_type="user_service",
                target_id=usvc.id,
                error_code="payment_refunded_to_balance",
            )
            await self._rollback_promo(payment, usvc)

        payment.status = PayStatus.REFUNDED
        payment.private_data = {
            **(payment.private_data or {}),
            "refund": {
                "manual": "balance",
                "amount": str(credited),
                "actor_id": actor_id,
            },
        }
        await audit(
            self.s,
            action="payment.refund_to_balance",
            target_type="payment",
            target_id=payment.id,
            result="ok",
            meta={
                "actor_id": actor_id,
                "amount": str(credited),
                "user_svc_id": payment.user_svc_id,
            },
        )
        await self.s.flush()
        await self._fire_payment_trigger(payment, TriggerEvent.PAYMENT_REFUNDED)
        if commit:
            await self.s.commit()
        return payment

    async def _fulfill(
        self,
        payment: UserPaymentsModel,
        acc: UserModel | None,
        credited: Decimal,
    ) -> None:
        """Идемпотентно выдать/продлить/апгрейдить оплаченную услугу."""
        # Блокируем платёж на всё время выдачи: параллельный refund через
        # claim_refund не должен отозвать услугу, пока её выдают. Если платёж
        # уже ушёл в REFUNDING/REVIEW, выдача не начинается.
        if hasattr(payment, "_sa_instance_state"):
            locked = await self.s.get(
                UserPaymentsModel, payment.id, populate_existing=True, with_for_update=True
            )
            if locked is None:
                return
            payment = locked
            if payment.status != PayStatus.PAID:
                return
        if payment.target == PayTarget.SERVICE and payment.user_svc_id:
            usvc = await self.s.get(
                UserServicesModel, payment.user_svc_id, populate_existing=True, with_for_update=True
            )
            if usvc is None:
                await self._handle_missing_service(
                    payment, acc, credited, reason="service_not_found"
                )
                return
            service = await self.s.get(ServiceModel, usvc.service_id)
            if service is None:
                await self._handle_missing_service(
                    payment, acc, credited, reason="catalog_service_not_found"
                )
                return
            if usvc.status in (UsvcStatus.CANCELLED, UsvcStatus.EXPIRED):
                await self._handle_missing_service(
                    payment, acc, credited, reason="service_cancelled"
                )
                return
            if usvc.status in (UsvcStatus.ACTIVE, UsvcStatus.PROVISIONING):
                payment.private_data = {
                    **(payment.private_data or {}),
                    "fulfilled_payment_id": payment.id,
                }
                return
            if usvc.status not in (UsvcStatus.PENDING, UsvcStatus.FAILED):
                await self._handle_missing_service(
                    payment, acc, credited, reason="service_unavailable"
                )
                return
            if (usvc.private_data or {}).get("delivery_credit"):
                return
            usvc._current_payment_id = payment.id
            promo_id = (usvc.private_data or {}).get("promocode_id")
            if promo_id:
                ok, reason = await self._redeem_promo(promo_id, payment, usvc)
                if not ok:
                    payment.status = PayStatus.REVIEW
                    payment.paid_at = None
                    payment.private_data = {
                        **(payment.private_data or {}),
                        "review_reason": reason,
                    }
                    await self._queue_payment_review(payment, reason or "promo_failed")
                    return
            usvc.private_data = {
                **(usvc.private_data or {}),
                "charged_via": "payment",
                "delivery_payment_id": payment.id,
            }
            await self._enqueue_service_delivery(payment, usvc)
        elif payment.target == PayTarget.RENEW and payment.user_svc_id:
            usvc = await self.s.scalar(
                select(UserServicesModel)
                .where(UserServicesModel.id == payment.user_svc_id)
                .with_for_update()
            )
            if usvc is None:
                await self._handle_missing_service(
                    payment, acc, credited, reason="renew_service_not_found"
                )
                return
            service = await self.s.get(ServiceModel, usvc.service_id)
            if service is None:
                await self._handle_missing_service(
                    payment, acc, credited, reason="renew_catalog_service_not_found"
                )
                return
            renew_meta = (payment.private_data or {}).get("renew") or {}
            promo_id = renew_meta.get("promocode_id")
            if promo_id:
                ok, reason = await self._redeem_promo(promo_id, payment, usvc)
                if not ok:
                    payment.status = PayStatus.REVIEW
                    payment.paid_at = None
                    payment.private_data = {
                        **(payment.private_data or {}),
                        "review_reason": reason,
                    }
                    await self._queue_payment_review(payment, reason or "promo_failed")
                    return
            period = int(renew_meta.get("period") or getattr(usvc, "duration", 0) or 0)
            target_config = (
                renew_meta.get("target_config")
                if renew_meta.get("config_changed")
                else None
            )
            request_payload = {
                "source": "payment",
                "payment_id": payment.id,
                "service_id": usvc.service_id,
                "duration": period,
                "target_config": target_config if isinstance(target_config, dict) else None,
                "price": str(renew_meta.get("price") or usvc.price),
                "promocode_id": promo_id,
                "config_changed": bool(renew_meta.get("config_changed")),
            }
            await self._enqueue_paid_service_operation(
                payment, usvc, OperationKind.SERVICE_RENEW, request_payload
            )
        elif payment.target == PayTarget.UPGRADE and payment.user_svc_id:
            usvc = await self.s.scalar(
                select(UserServicesModel)
                .where(UserServicesModel.id == payment.user_svc_id)
                .with_for_update()
            )
            if usvc is None:
                await self._handle_missing_service(
                    payment, acc, credited, reason="upgrade_service_not_found"
                )
                return
            service = await self.s.get(ServiceModel, usvc.service_id)
            if service is None:
                await self._handle_missing_service(
                    payment, acc, credited, reason="upgrade_catalog_service_not_found"
                )
                return
            up_meta = (payment.private_data or {}).get("upgrade") or {}
            promo_id = up_meta.get("promocode_id")
            if promo_id:
                ok, reason = await self._redeem_promo(promo_id, payment, usvc)
                if not ok:
                    payment.status = PayStatus.REVIEW
                    payment.paid_at = None
                    payment.private_data = {
                        **(payment.private_data or {}),
                        "review_reason": reason,
                    }
                    await self._queue_payment_review(payment, reason or "promo_failed")
                    return
            new_cfg = up_meta.get("new_config")
            if not isinstance(new_cfg, dict):
                return
            request_payload = {
                "source": "payment",
                "payment_id": payment.id,
                "service_id": usvc.service_id,
                "new_config": new_cfg,
                "new_price": str(up_meta.get("new_price") or usvc.price),
                "old_config": up_meta.get("old_config"),
                "old_price": str(up_meta.get("old_price") or usvc.price),
                "promocode_id": promo_id,
            }
            await self._enqueue_paid_service_operation(
                payment, usvc, OperationKind.SERVICE_UPGRADE, request_payload
            )
        else:
            if payment.target in (PayTarget.SERVICE, PayTarget.RENEW, PayTarget.UPGRADE):
                await self._handle_missing_service(
                    payment, acc, credited, reason="user_svc_id_missing"
                )
                return
            # пополнение баланса
            if acc is not None:
                acc.balance += credited

    async def _enqueue_service_delivery(
        self,
        payment: UserPaymentsModel,
        usvc: UserServicesModel,
    ) -> None:
        """Создать операцию выдачи и поставить svc_deliver в outbox."""
        try:
            op, created = await create_operation(
                self.s,
                account_id=payment.account_id,
                actor_id=None,
                kind=OperationKind.SERVICE_CREATE,
                target_type="user_service",
                target_id=usvc.id,
                request_payload={
                    "via": "payment",
                    "payment_id": payment.id,
                    "service_id": usvc.service_id,
                },
            )
        except HTTPException as exc:
            if exc.status_code == status.HTTP_409_CONFLICT:
                await self._queue_operation_conflict(
                    payment, usvc, str(exc.detail)
                )
                return
            raise
        if created:
            await schedule_delivery(
                self.s,
                usvc.id,
                utc_now(),
                payload={
                    "via": "payment",
                    "payment_id": payment.id,
                    "operation_id": op.id,
                },
                rearm=False,
            )
        payment.private_data = {
            **(payment.private_data or {}),
            "fulfilled_payment_id": payment.id,
            "fulfill_operation_id": op.id,
        }

    async def _queue_operation_conflict(
        self,
        payment: UserPaymentsModel,
        usvc: UserServicesModel,
        detail: str,
    ) -> None:
        payment.status = PayStatus.REVIEW
        payment.paid_at = None
        payment.private_data = {
            **(payment.private_data or {}),
            "review_reason": "operation_conflict",
            "operation_conflict": detail[:256],
        }
        await self._queue_payment_review(payment, "operation_conflict")
        await audit(
            self.s,
            action="payment.fulfillment_operation_conflict",
            target_type="payment",
            target_id=payment.id,
            result="warn",
            meta={"target": str(payment.target), "user_svc_id": usvc.id},
        )

    async def _enqueue_paid_service_operation(
        self,
        payment: UserPaymentsModel,
        usvc: UserServicesModel,
        kind: str,
        request_payload: dict,
    ) -> None:
        """Создать операцию renew/upgrade, оплаченную провайдером, и outbox-задачу."""
        try:
            op, created = await create_operation(
                self.s,
                account_id=payment.account_id,
                actor_id=None,
                kind=kind,
                target_type="user_service",
                target_id=usvc.id,
                request_payload=request_payload,
            )
        except HTTPException as exc:
            if exc.status_code == status.HTTP_409_CONFLICT:
                await self._queue_operation_conflict(
                    payment, usvc, str(exc.detail)
                )
                return
            raise
        if created:
            await enqueue_operation_task(
                self.s,
                op,
                payload={
                    "payment_id": payment.id,
                    "user_svc_id": usvc.id,
                },
            )
        payment.private_data = {
            **(payment.private_data or {}),
            "fulfill_operation_id": op.id,
            "fulfilled_payment_id": payment.id,
        }

    async def _resume_fulfillment(self, payment: UserPaymentsModel) -> None:
        """Повторно выполнить выдачу для PAID-платежа без маркера завершения."""
        acc = await lock_account(self.s, payment.account_id)
        credited = (
            payment.base_amount
            if payment.base_amount is not None
            else payment.amount
        )
        try:
            await self._fulfill(payment, acc, credited)
        except Exception as exc:  # noqa: BLE001 — PAID уже подтверждён провайдером
            usvc = None
            if payment.user_svc_id:
                usvc = await self.s.get(UserServicesModel, payment.user_svc_id)
            if usvc is not None and usvc.status not in (
                UsvcStatus.ACTIVE,
                UsvcStatus.CANCELLED,
                UsvcStatus.EXPIRED,
            ):
                usvc.status = UsvcStatus.FAILED
                usvc.error = str(exc)[:512]
                await schedule_delivery_retry(self.s, usvc.id, utc_now())
            payment.status = PayStatus.REVIEW
            payment.private_data = {
                **(payment.private_data or {}),
                "review_reason": "fulfillment_error",
                "fulfillment_error": str(exc)[:512],
            }
            await audit(
                self.s,
                action="payment.fulfillment_error",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={"target": str(payment.target), "error": str(exc)[:256]},
            )
            return
        if payment.status == PayStatus.PAID:
            payment.private_data = {
                **(payment.private_data or {}),
                "fulfilled_payment_id": payment.id,
            }

    async def _settle(
        self, payment: UserPaymentsModel, priv: dict, *, commit: bool = True
    ) -> None:
        """Провести успешный платёж: баланс или выдача оплаченной услуги."""
        if priv.get("external_id"):
            payment.external_id = str(priv["external_id"])

        paid_currency = priv.get("paid_currency")
        if paid_currency and str(paid_currency).strip().upper() != payment.currency.strip().upper():
            payment.status = PayStatus.REVIEW
            payment.private_data = {
                **(payment.private_data or {}),
                "review_reason": "currency_mismatch",
                "expected_currency": payment.currency,
                "paid_currency": str(paid_currency),
            }
            await audit(
                self.s,
                action="payment.currency_mismatch",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={"expected": payment.currency, "got": str(paid_currency)},
            )
            await self._queue_payment_review(payment, "currency_mismatch")
            return

        raw_paid = priv.get("paid_amount")
        actual_paid: Decimal | None = None
        if raw_paid is not None and str(raw_paid).strip() != "":
            try:
                actual_paid = Decimal(str(raw_paid).strip())
            except (InvalidOperation, ValueError):
                payment.status = PayStatus.REVIEW
                payment.private_data = {
                    **(payment.private_data or {}),
                    "review_reason": "invalid_paid_amount",
                    "raw_paid_amount": str(raw_paid)[:64],
                }
                await self._queue_payment_review(payment, "invalid_paid_amount")
                return

        if actual_paid is not None and (
            not actual_paid.is_finite() or actual_paid <= Decimal("0")
        ):
            payment.status = PayStatus.REVIEW
            payment.private_data = {
                **(payment.private_data or {}),
                "review_reason": "invalid_paid_amount",
                "paid": str(actual_paid),
            }
            await audit(
                self.s,
                action="payment.invalid_paid_amount",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={"paid": str(actual_paid), "target": str(payment.target)},
            )
            await self._queue_payment_review(payment, "invalid_paid_amount")
            return

        if payment.target in (PayTarget.SERVICE, PayTarget.RENEW, PayTarget.UPGRADE):
            if actual_paid is not None and actual_paid < payment.amount:
                payment.status = PayStatus.REVIEW
                payment.private_data = {
                    **(payment.private_data or {}),
                    "review_reason": "underpayment",
                    "expected": str(payment.amount),
                    "paid": str(actual_paid),
                }
                await audit(
                    self.s,
                    action="payment.underpayment",
                    target_type="payment",
                    target_id=payment.id,
                    result="warn",
                    meta={"expected": str(payment.amount), "paid": str(actual_paid)},
                )
                await self._queue_payment_review(payment, "underpayment")
                return

        payment.status = PayStatus.PAID
        payment.paid_at = utc_now()

        acc = await lock_account(self.s, payment.account_id)
        credited = await self._credited_amount(payment, actual_paid=actual_paid)

        # Пополнение баланса: начисление и commit строго в одной транзакции под
        # lock_account FOR UPDATE. Иначе повторный коммит отпускает блокировку,
        # и параллельное списание теряет начисление (lost update).
        if payment.target == PayTarget.BALANCE:
            if acc is not None:
                acc.balance += credited
            payment.private_data = {
                **(payment.private_data or {}),
                "fulfilled_payment_id": payment.id,
            }
            await self._fire_payment_trigger(payment, TriggerEvent.PAYMENT_PAID)
            await self.s.flush()
            if commit:
                await self.s.commit()
            return

        # service/renew/upgrade: в той же транзакции создаётся заказ/операция
        # и outbox-задача; Lua-вызовов под этой транзакцией нет.
        await self._fulfill(payment, acc, credited)
        if payment.status == PayStatus.PAID:
            payment.private_data = {
                **(payment.private_data or {}),
                "fulfilled_payment_id": payment.id,
            }
            await self._fire_payment_trigger(payment, TriggerEvent.PAYMENT_PAID)
        await self.s.flush()
        if commit:
            await self.s.commit()

    async def _credited_amount(
        self, payment: UserPaymentsModel, actual_paid: Decimal | None = None
    ) -> Decimal:
        """Сумма зачисления в базовой валюте инстанса.

        Если шлюз не прислал отдельную ``actual_paid`` и ``base_amount`` уже
        зафиксирован при создании платежа (до комиссии шлюза), возвращаем его,
        иначе пересчитываем фактически оплаченную сумму по ``payment.fx_rate``.
        """
        if payment.base_amount is not None:
            expected_paid = payment.amount
            if expected_paid <= Decimal("0"):
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "invalid payment amount"
                )
            if actual_paid is not None:
                actual_paid = min(actual_paid, expected_paid)
            if actual_paid is None or actual_paid == expected_paid:
                return payment.base_amount.quantize(_CENT, rounding=ROUND_HALF_UP)
            ratio = actual_paid / expected_paid
            credited = (payment.base_amount * ratio).quantize(
                _CENT, rounding=ROUND_HALF_UP
            )
            payment.base_amount = credited
            return credited

        paid = actual_paid if actual_paid is not None else payment.amount
        if self.fx is None:
            return paid

        locked_rate = payment.fx_rate
        credited, rate, base = await self.fx.to_base(
            paid, payment.currency, locked_rate=locked_rate
        )
        payment.base_amount = credited
        payment.base_currency = base
        if locked_rate is None:
            payment.fx_rate = rate
        return credited

    async def _redeem_promo(
        self, promo_id: int, payment: UserPaymentsModel, usvc: UserServicesModel
    ) -> tuple[bool, str | None]:
        """Погасить промокод заказа ровно один раз.

        Блокировка строки промокода обязательна: в `purchases.py` лок берётся
        при создании заказа и отпускается на коммите, поэтому два платежа с
        одним одноразовым кодом доходят сюда одновременно и без FOR UPDATE оба
        не видят чужой `PromoUseModel`.
        """
        from models.promo_catalogs import PromoCatalogsModel

        promo = await self.s.scalar(
            select(PromoCodesModel)
            .where(PromoCodesModel.id == promo_id)
            .with_for_update()
        )
        if promo is None:
            return True, None
        already_order = await self.s.scalar(
            select(PromoUseModel).where(
                PromoUseModel.promocode_id == promo.id,
                PromoUseModel.order_id == usvc.id,
            )
        )
        if already_order is not None:
            usvc.private_data = {
                **(getattr(usvc, "private_data", None) or {}),
                "promo_redeemed": True,
            }
            return True, None

        reservation = await self.s.scalar(
            select(PromoReservationsModel)
            .where(
                PromoReservationsModel.promocode_id == promo.id,
                PromoReservationsModel.account_id == payment.account_id,
                PromoReservationsModel.order_id == usvc.id,
            )
            .with_for_update()
        )
        if reservation is not None:
            # Квота уже занята резервом при создании счёта: превращаем
            # резерв в факт использования без повторного used_count += 1.
            await self.s.delete(reservation)
            await cancel_promo_reservation_expire(self.s, reservation.id)
            self.s.add(
                PromoUseModel(
                    promocode_id=promo.id,
                    account_id=payment.account_id,
                    order_id=usvc.id,
                )
            )
            usvc.private_data = {
                **(getattr(usvc, "private_data", None) or {}),
                "promo_redeemed": True,
            }
            await audit(
                self.s,
                action="promo_reservation_consumed",
                target_type="payment",
                target_id=payment.id,
                result="ok",
                meta={"promocode_id": promo.id, "order_id": usvc.id},
            )
            return True, None

        already_user = await self.s.scalar(
            select(PromoUseModel).where(
                PromoUseModel.promocode_id == promo.id,
                PromoUseModel.account_id == payment.account_id,
            )
        )
        if already_user is not None:
            await audit(
                self.s,
                action="promo_use_duplicate_user",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={"promocode_id": promo.id, "order_id": usvc.id},
            )
            return False, "promo_already_used"

        catalog = await self.s.get(PromoCatalogsModel, promo.catalog_id)
        if catalog is not None and catalog.per_user is not None:
            distinct_codes_used = await self.s.scalar(
                select(func.count(func.distinct(PromoUseModel.promocode_id)))
                .select_from(PromoUseModel)
                .join(
                    PromoCodesModel,
                    PromoUseModel.promocode_id == PromoCodesModel.id,
                )
                .where(
                    PromoCodesModel.catalog_id == catalog.id,
                    PromoUseModel.account_id == payment.account_id,
                )
            )
            if (distinct_codes_used or 0) >= catalog.per_user:
                await audit(
                    self.s,
                    action="promo_use_per_user_exhausted",
                    target_type="payment",
                    target_id=payment.id,
                    result="warn",
                    meta={"promocode_id": promo.id, "order_id": usvc.id},
                )
                return False, "promo_per_user_exhausted"

        if promo.max_uses is not None and promo.used_count >= promo.max_uses:
            await audit(
                self.s,
                action="promo_use_exhausted",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={"promocode_id": promo.id, "order_id": usvc.id},
            )
            return False, "promo_exhausted"

        self.s.add(
            PromoUseModel(
                promocode_id=promo.id,
                account_id=payment.account_id,
                order_id=usvc.id,
            )
        )
        promo.used_count += 1
        usvc.private_data = {
            **(getattr(usvc, "private_data", None) or {}),
            "promo_redeemed": True,
        }
        return True, None


def _blank_account() -> UserModel:
    """Заглушка аккаунта для контекста вебхука (реальный платёж ищем по ответу)."""
    return UserModel(
        id=0,
        login="",
        email=None,
        balance=Decimal("0"),
        bonus_balance=Decimal("0"),
    )


def _blank_payment(provider_slug: str) -> UserPaymentsModel:
    """Пустой платёж-заглушка для контекста вебхука."""
    return UserPaymentsModel(
        id=0,
        account_id=0,
        provider=provider_slug,
        amount=Decimal("0"),
        currency="RUB",
        status=PayStatus.PENDING,
        target=PayTarget.BALANCE,
        public_data={},
        private_data={},
    )


async def get_pay_mngr(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    dispatcher: TriggerDispatcher = Depends(get_dispatcher),
    bus: LuaBus = Depends(get_lua_bus_configured),
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> PayMngr:
    cfg = request.app.state.settings
    secbox = make_secbox(cfg)
    fx = FxRates(settings, request.app.state.valkey, bus=bus, session=session, box=secbox)
    recheck_after = await settings.get_int(
        "billing.pay_recheck.after_sec", cfg.BILLING_PAY_RECHECK_AFTER
    )
    return PayMngr(
        session,
        bus,
        secbox,
        dispatcher,
        fx,
        cfg=cfg,
        recheck_after_sec=recheck_after,
    )


def get_pay_providers_mngr(
    session: AsyncSession = Depends(get_db_session),
) -> PaymentProvidersMngr:
    return PaymentProvidersMngr(session)


__all__ = ["PayMngr", "get_pay_mngr", "get_pay_providers_mngr"]
