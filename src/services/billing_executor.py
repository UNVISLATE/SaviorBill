"""Доменный исполнитель фоновых задач биллинга (без цикла поллинга БД)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import valkey.asyncio as valkey
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import AppConfig
from dependencies.mail import build_mail_svc
from dependencies.payment import PayMngr
from dependencies.sec import make_secbox
from dependencies.triggers import build_dispatcher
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
from lifecycle.delivery import get_issuer
from lua.bus import LuaBus
from lua.integrations.delivery import LuaService
from messaging.mediabus import MediaBus
from models.service import ServiceModel
from models.system_media import SystemMediaMngr, all_storage_keys
from models.system_settings import SystemSettingsMngr
from models.user import UserModel
from models.user_payments import UserPaymentsModel
from models.user_services import UserServicesModel
from models.worker_jobs import WorkerJobsMngr
from services.account import lock_account
from services.account_events import publish_account_event, publish_order_updated
from services.audit import audit
from services.fx import FxRates
from services.operations import (
    create_operation,
    enqueue_operation_task,
    finish_operation,
    mark_operation_processing,
    publish_operation_updated,
)
from services.trigger_events import enqueue_trigger_event
from services.scheduler_outbox import (
    ScheduledTasksMngr,
    reschedule_delivery,
    schedule_auto_renew,
    schedule_delivery,
    schedule_delivery_retry,
    schedule_payment_recheck,
    schedule_promo_reservation_expire,
    schedule_provision_poll,
    schedule_service_expire,
)
from telemetry.task_log import TaskLog
from utils.datetime_utils import utc_now

log = logging.getLogger("saviorbill.billing.executor")

_DELIVERY_MAX_ATTEMPTS = 3
_DELIVERY_BACKOFF_SEC = 60
_DEFAULT_STALE_JOB_SEC = 300


class BillingExecutor:
    """Чистая доменная логика исполнения отложенных и периодических задач."""

    def __init__(
        self,
        vk: valkey.Valkey,
        cfg: AppConfig,
        task_log: TaskLog | None = None,
        diagnostics_sink=None,  # noqa: ANN001
    ) -> None:
        self.vk = vk
        self.cfg = cfg
        self.task_log = task_log
        self.diagnostics_sink = diagnostics_sink

    # --- зависимости для транзакции ----------------------------------------
    async def _bus(self, session: AsyncSession) -> LuaBus:
        settings = SystemSettingsMngr(
            session, self.vk, make_secbox(self.cfg), self.cfg.SETTINGS_CACHE_TTL
        )
        timeout = await settings.get_int(
            "lua.call_timeout_sec", self.cfg.LUA_CALL_TIMEOUT
        )
        max_retries = await settings.get_int("lua.max_retries", 2)
        backoff = await settings.get_int("lua.retry_backoff_sec", 5)
        memory_warn_mb = await settings.get_int(
            "lua.memory_warn_mb", self.cfg.LUA_MEMORY_WARN_MB
        )
        return LuaBus(
            self.vk,
            self.cfg.LUA_TASK_STREAM,
            default_timeout=timeout or self.cfg.LUA_CALL_TIMEOUT,
            max_retries=max_retries or 0,
            retry_backoff=backoff or 0,
            task_stream_maxlen=self.cfg.LUA_TASK_STREAM_MAXLEN,
            task_log=self.task_log,
            signing_key=self.cfg.BUS_SIGNING_KEY,
            memory_warn_mb=memory_warn_mb or self.cfg.LUA_MEMORY_WARN_MB,
            diagnostics_sink=self.diagnostics_sink,
        )

    async def _dispatcher(self, session: AsyncSession, *, bus: LuaBus | None = None):
        settings = SystemSettingsMngr(
            session, self.vk, make_secbox(self.cfg), self.cfg.SETTINGS_CACHE_TTL
        )
        if bus is None:
            bus = await self._bus(session)

        async def _mail_factory():
            return await build_mail_svc(settings, self.cfg, bus=bus, session=session)

        return build_dispatcher(session, settings, bus, _mail_factory, self.cfg)

    async def _pay_mngr(self, session: AsyncSession) -> PayMngr:
        box = make_secbox(self.cfg)
        settings = SystemSettingsMngr(
            session, self.vk, box, self.cfg.SETTINGS_CACHE_TTL
        )
        bus = await self._bus(session)
        dispatcher = await self._dispatcher(session)
        recheck_after = await settings.get_int(
            "billing.pay_recheck.after_sec", self.cfg.BILLING_PAY_RECHECK_AFTER
        )
        return PayMngr(
            session,
            bus,
            box,
            dispatcher,
            FxRates(settings, self.vk, bus=bus, session=session, box=box),
            cfg=self.cfg,
            recheck_after_sec=recheck_after,
        )

    async def _usvc_mngr(
        self, session: AsyncSession, *, bus: LuaBus | None = None
    ) -> UserServicesMngr:
        if bus is None:
            bus = await self._bus(session)
        dispatcher = await self._dispatcher(session, bus=bus)
        return UserServicesMngr(
            session, bus, make_secbox(self.cfg), dispatcher=dispatcher
        )

    def media_bus(self) -> MediaBus:
        return MediaBus(
            self.vk,
            self.cfg.MEDIA_TASK_STREAM,
            self.cfg.MEDIA_TASK_STREAM_MAXLEN,
            signing_key=self.cfg.BUS_SIGNING_KEY,
        )

    async def _mark_delivery_operation_processing(
        self, session: AsyncSession, operation_id: int | None
    ):
        if operation_id is None:
            return None
        from models.operations import OperationModel

        op = await session.scalar(
            select(OperationModel)
            .where(OperationModel.id == int(operation_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if op is None or op.status in OperationStatus.TERMINAL:
            return None
        if op.status == OperationStatus.PENDING:
            mark_operation_processing(op)
        return op

    async def _finish_delivery_operation(
        self,
        session: AsyncSession,
        operation_id: int | None,
        *,
        status: str,
        result_payload: dict | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ):
        if operation_id is None:
            return None
        from models.operations import OperationModel

        op = await session.scalar(
            select(OperationModel)
            .where(OperationModel.id == int(operation_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if op is None or op.status in OperationStatus.TERMINAL:
            return None
        if op.status == OperationStatus.PENDING:
            mark_operation_processing(op)
        finish_operation(
            op,
            status=status,
            result_payload=result_payload,
            error_code=error_code,
            error_message=error_message[:2000] if error_message else None,
        )
        return op

    # --- единый контур асинхронных операций --------------------------------
    async def exec_operation(
        self,
        sm: async_sessionmaker[AsyncSession],
        operation_id: int,
    ) -> None:
        from services import operation_flows
        from services import service_operations  # noqa: F401 - регистрирует handlers

        await operation_flows.run_operation(self, sm, operation_id)

    async def fail_operation_in_session(
        self,
        session: AsyncSession,
        operation_id: int,
        error_message: str,
    ):
        from services import operation_flows
        from services import service_operations  # noqa: F401 - регистрирует compensators

        return await operation_flows.fail_operation_in_session(
            self, session, operation_id, error_message
        )

    async def exec_trigger_event(
        self,
        sm: async_sessionmaker[AsyncSession],
        payload: dict,
    ) -> None:
        """Исполнить триггерное событие из event-outbox (вне HTTP-запроса)."""
        event = str(payload.get("event") or "")
        ctx = dict(payload.get("ctx") or {})
        if not event:
            return
        async with sm() as session:
            dispatcher = await self._dispatcher(session)
            await dispatcher.fire(event, ctx, raise_on_failure=True)
            await session.commit()

    # --- первичная доставка (сети из коротких транзакций) -----------------
    async def exec_notification_send(
        self,
        sm: async_sessionmaker[AsyncSession],
        notification_id: int,
        payload: dict | None = None,
    ) -> None:
        """Deliver one scheduled/admin notification definition run."""
        from models.notifications import NotificationModel
        from services.notifications import (
            TASK_KIND,
            deliver_notification_definition,
            ensure_utc,
            notification_event_payload,
            task_dedup_key,
        )

        payload = dict(payload or {})
        events: list[tuple[int, dict]] = []
        async with sm() as session:
            definition = await session.scalar(
                select(NotificationModel)
                .where(NotificationModel.id == int(notification_id))
                .with_for_update()
            )
            if definition is None or definition.status not in ("sending", "scheduled"):
                return
            settings = SystemSettingsMngr(
                session, self.vk, make_secbox(self.cfg), self.cfg.SETTINGS_CACHE_TTL
            )
            run_id = str(payload.get("run_id") or utc_now().isoformat())
            created = await deliver_notification_definition(
                session, definition, settings, run_id=run_id
            )
            events = [
                (int(row.account_id), notification_event_payload(row))
                for row in created
            ]
            now = utc_now()
            if definition.sent_at is None:
                definition.sent_at = now
            definition.last_run_at = now
            definition.updated_at = now
            if definition.recurrence == "daily":
                base = ensure_utc(definition.scheduled_at) or now
                next_run = base + timedelta(days=1)
                while next_run <= now:
                    next_run += timedelta(days=1)
                until = ensure_utc(definition.repeat_until)
                if until is not None and next_run > until:
                    definition.scheduled_at = next_run
                    definition.status = "sent"
                else:
                    definition.scheduled_at = next_run
                    definition.status = "scheduled"
                    await ScheduledTasksMngr(session).upsert(
                        dedup_key=task_dedup_key(definition.id),
                        task_kind=TASK_KIND,
                        ref_id=definition.id,
                        run_at=next_run,
                        payload={"run_id": next_run.isoformat()},
                        max_attempts=5,
                        rearm=True,
                    )
            else:
                definition.status = "sent"
            await session.commit()

        for account_id, data in events:
            try:
                await publish_account_event(
                    self.vk,
                    account_id,
                    "notification.created",
                    data,
                    event_id=f"notification:{data.get('id')}",
                )
            except Exception:  # noqa: BLE001 - realtime hint is best-effort
                log.exception("notification SSE publish failed account=%s", account_id)

    async def exec_service_delivery(
        self,
        sm: async_sessionmaker[AsyncSession],
        usvc_id: int,
        *,
        payload: dict | None = None,
    ) -> None:
        """Выдать услугу: prepare -> Lua без БД -> apply/refund."""
        payload = dict(payload or {})
        payment_id_raw = payload.get("payment_id")
        payment_id = int(payment_id_raw) if payment_id_raw is not None else None
        operation_id_raw = payload.get("operation_id")
        operation_id = int(operation_id_raw) if operation_id_raw is not None else None
        force = bool(payload.get("force"))
        action = ServiceAction.CREATE
        plan = None
        bus = None
        delivery_kind = None
        blocked_reason = None
        account_id: int | None = None

        try:
            async with sm() as session:
                row = await session.get(UserServicesModel, usvc_id)
                if row is None:
                    return
                if row.status in (
                    UsvcStatus.ACTIVE,
                    UsvcStatus.PROVISIONING,
                    UsvcStatus.CANCELLED,
                    UsvcStatus.EXPIRED,
                ):
                    return
                if (row.private_data or {}).get("delivery_credit") and not force:
                    return
                account_id = row.account_id
                service = await session.get(ServiceModel, row.service_id)
                if service is None:
                    blocked_reason = "service_not_found"
                else:
                    delivery_kind = service.delivery
                    if payment_id is not None:
                        payment = await session.get(UserPaymentsModel, payment_id)
                        if payment is None or payment.status != PayStatus.PAID:
                            blocked_reason = "payment_not_paid"
                    if blocked_reason is None and delivery_kind == Delivery.LUA:
                        acc = await session.get(UserModel, row.account_id)
                        if acc is None:
                            blocked_reason = "account_not_found"
                        else:
                            if bus is None:
                                bus = await self._bus(session)
                            issuer = get_issuer(
                                service.delivery,
                                session,
                                bus,
                                None,
                                dispatcher=None,
                            )
                            if isinstance(issuer, LuaService):
                                if payment_id is not None:
                                    row._current_payment_id = payment_id
                                plan = await issuer.prepare_action(
                                    row, service, acc, action
                                )
                            else:
                                blocked_reason = "delivery_kind_mismatch"
                    elif blocked_reason is None and delivery_kind != Delivery.KEY:
                        blocked_reason = "unknown_delivery_kind"
        except Exception as exc:  # noqa: BLE001 - prepare failure -> retry/compensate
            log.exception("delivery prepare failed usvc=%s", usvc_id)
            await self._fail_service_delivery(
                sm, usvc_id, exc, operation_id=operation_id
            )
            return

        if blocked_reason:
            await self._fail_service_delivery(
                sm,
                usvc_id,
                RuntimeError(blocked_reason),
                terminal=True,
                compensate=blocked_reason != "payment_not_paid",
                operation_id=operation_id,
            )
            return

        res: dict | None = None
        if plan is not None and bus is not None:
            try:
                res = await bus.call(
                    "run_script",
                    plan.payload,
                    metric_label=plan.metric_label,
                )
            except Exception as exc:  # noqa: BLE001 - Lua error -> retry/refund
                await self._fail_service_delivery(
                    sm, usvc_id, exc, operation_id=operation_id
                )
                return

        trigger_event: str | None = None
        trigger_ctx: dict | None = None
        order_event: dict | None = None
        finished_op = None
        if account_id is None:
            return
        try:
            async with sm() as session:
                acc = await lock_account(session, account_id)
                usvc = await session.scalar(
                    select(UserServicesModel)
                    .where(UserServicesModel.id == usvc_id)
                    .with_for_update()
                )
                if usvc is None or acc is None:
                    return
                if usvc.status in (
                    UsvcStatus.ACTIVE,
                    UsvcStatus.PROVISIONING,
                    UsvcStatus.CANCELLED,
                    UsvcStatus.EXPIRED,
                ):
                    return
                if (usvc.private_data or {}).get("delivery_credit") and not force:
                    return

                if payment_id is not None:
                    payment = await session.get(UserPaymentsModel, payment_id)
                    if payment is None or payment.status != PayStatus.PAID:
                        usvc.status = UsvcStatus.FAILED
                        usvc.error = "payment_not_paid"
                        finished_op = await self._finish_delivery_operation(
                            session,
                            operation_id,
                            status=OperationStatus.FAILED,
                            error_code="payment_not_paid",
                            error_message="payment is not paid",
                        )
                        await self._audit_delivery(
                            session,
                            usvc,
                            "service.delivery.payment_not_paid",
                        )
                        await session.commit()
                        await publish_order_updated(
                            self.vk,
                            usvc.account_id,
                            usvc.id,
                            usvc.service_id,
                            usvc.status,
                        )
                        if finished_op is not None:
                            await publish_operation_updated(self.vk, finished_op)
                        return

                service = await session.get(ServiceModel, usvc.service_id)
                if service is None:
                    raise RuntimeError("service_not_found")
                if delivery_kind is not None and service.delivery != delivery_kind:
                    raise RuntimeError("delivery_kind_changed")
                if bus is None:
                    bus = await self._bus(session)
                box = make_secbox(self.cfg)
                dispatcher = (
                    await self._dispatcher(session, bus=bus)
                    if service.delivery == Delivery.KEY
                    else None
                )
                mngr = UserServicesMngr(
                    session, bus, box, dispatcher=dispatcher
                )

                if service.delivery == Delivery.KEY:
                    issuer = get_issuer(
                        service.delivery,
                        session,
                        bus,
                        box,
                        dispatcher=dispatcher,
                    )
                    await issuer.issue(usvc, service, acc)
                elif service.delivery == Delivery.LUA:
                    if plan is None or res is None:
                        raise RuntimeError("missing_lua_result")
                    LuaService.apply_action(
                        usvc, action, res, plan.resolved_version
                    )
                else:
                    raise RuntimeError("unknown_delivery_kind")

                if usvc.status == UsvcStatus.FAILED:
                    raise RuntimeError(usvc.error or "delivery_failed")
                if usvc.status == UsvcStatus.PROVISIONING:
                    poll_cfg = (usvc.private_data or {}).get("_provisioning") or {}
                    interval = int(poll_cfg.get("interval_sec") or 15)
                    usvc.error = None
                    await schedule_provision_poll(
                        session, usvc.id, utc_now() + timedelta(seconds=interval)
                    )
                    trigger_event = trigger_event or "service.provisioning.started"
                    order_event = {
                        "account_id": acc.id,
                        "order_id": usvc.id,
                        "service_id": service.id,
                        "status": usvc.status,
                    }
                else:
                    usvc.status = UsvcStatus.ACTIVE
                    usvc.delivered_at = utc_now()
                    usvc.error = None
                    mngr._apply_default_expiry(usvc)
                    await mngr._credit_referral(acc, service, usvc.price)
                    promo_id = (usvc.private_data or {}).get("promocode_id")
                    if promo_id and not (usvc.private_data or {}).get("promo_redeemed"):
                        from models.promo_codes import PromoCodesMngr, PromoCodesModel

                        promo = await session.get(PromoCodesModel, int(promo_id))
                        if promo is not None:
                            await PromoCodesMngr(session).record_use(
                                promo, acc, usvc.id
                            )
                            usvc.private_data = {
                                **(usvc.private_data or {}),
                                "promo_redeemed": True,
                            }
                    if usvc.expires_at is not None:
                        await schedule_service_expire(
                            session, usvc.id, usvc.expires_at
                        )
                    await mngr.schedule_auto_renew_if_enabled(usvc, service)
                    await self._audit_delivery(
                        session, usvc, "service.delivery.completed"
                    )
                    trigger_event = "service.delivered"
                    trigger_ctx = {
                        "order": {"id": usvc.id, "service_id": service.id},
                        "user": {"id": acc.id, "login": acc.login},
                        "service": {"id": service.id, "status": usvc.status},
                    }
                    order_event = {
                        "account_id": acc.id,
                        "order_id": usvc.id,
                        "service_id": service.id,
                        "status": usvc.status,
                    }
                if trigger_event == "service.provisioning.started":
                    trigger_ctx = {
                        "order": {"id": usvc.id, "service_id": service.id},
                        "user": {"id": acc.id, "login": acc.login},
                    }
                if usvc.status == UsvcStatus.PROVISIONING and operation_id is not None:
                    usvc.private_data = {
                        **(usvc.private_data or {}),
                        "_delivery_operation_id": operation_id,
                    }
                    finished_op = await self._mark_delivery_operation_processing(
                        session, operation_id
                    )
                else:
                    lua_ref = {}
                    if res is not None:
                        cid = res.get("_lua_cid")
                        if cid:
                            lua_ref["lua_cid"] = str(cid)
                        logs = res.get("logs")
                        if isinstance(logs, list) and logs:
                            lua_ref["lua_log_count"] = len(logs)
                    finished_op = await self._finish_delivery_operation(
                        session,
                        operation_id,
                        status=OperationStatus.SUCCEEDED,
                        result_payload={
                            "order_id": usvc.id,
                            "status": usvc.status,
                            "service_id": service.id,
                            **lua_ref,
                        },
                    )
                if trigger_event and trigger_ctx:
                    event_name = {
                        "service.provisioning.started": "service.provisioning.started",
                        "service.delivered": "service.delivered",
                    }.get(trigger_event, trigger_event)
                    await enqueue_trigger_event(
                        session,
                        event_name,
                        trigger_ctx,
                        event_id=f"svc:{usvc.id}:{event_name}:op:{operation_id or 0}",
                    )
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - apply error -> retry/compensate
            log.exception("delivery apply failed usvc=%s", usvc_id)
            await self._fail_service_delivery(
                sm, usvc_id, exc, operation_id=operation_id
            )
            return

        if order_event is not None:
            await publish_order_updated(
                self.vk,
                order_event["account_id"],
                order_event["order_id"],
                order_event["service_id"],
                order_event["status"],
            )
        if finished_op is not None:
            await publish_operation_updated(self.vk, finished_op)

    async def _fail_service_delivery(
        self,
        sm: async_sessionmaker[AsyncSession],
        usvc_id: int,
        exc: Exception,
        *,
        terminal: bool = False,
        compensate: bool = True,
        operation_id: int | None = None,
    ) -> None:
        order_event: dict | None = None
        finished_op = None
        try:
            async with sm() as session:
                row = await session.get(UserServicesModel, usvc_id)
                if row is None or row.status in (
                    UsvcStatus.ACTIVE,
                    UsvcStatus.PROVISIONING,
                    UsvcStatus.CANCELLED,
                    UsvcStatus.EXPIRED,
                ):
                    return
                if (row.private_data or {}).get("delivery_credit"):
                    return
                await lock_account(session, row.account_id)
                usvc = await session.scalar(
                    select(UserServicesModel)
                    .where(UserServicesModel.id == usvc_id)
                    .with_for_update()
                )
                if usvc is None or usvc.status in (
                    UsvcStatus.ACTIVE,
                    UsvcStatus.PROVISIONING,
                    UsvcStatus.CANCELLED,
                    UsvcStatus.EXPIRED,
                ):
                    return
                max_attempts, backoff = await self._delivery_limits(session)
                usvc.delivery_attempts = int(usvc.delivery_attempts or 0) + 1
                usvc.error = str(exc)[:512]
                is_terminal = terminal or usvc.delivery_attempts >= max_attempts
                if not is_terminal:
                    if usvc.status != UsvcStatus.FAILED:
                        usvc.status = UsvcStatus.PENDING
                    await reschedule_delivery(
                        session,
                        usvc_id,
                        utc_now() + timedelta(seconds=backoff),
                    )
                    await self._audit_delivery(
                        session,
                        usvc,
                        "service.delivery.retry_scheduled",
                        meta={
                            "attempt": usvc.delivery_attempts,
                            "error": str(exc)[:256],
                        },
                    )
                else:
                    usvc.status = UsvcStatus.FAILED
                    promo_id = (usvc.private_data or {}).get("promocode_id")
                    if promo_id and not (usvc.private_data or {}).get("promo_redeemed"):
                        from models.promo_codes import PromoCodesMngr

                        await PromoCodesMngr(session).release_for_order(
                            int(promo_id), usvc_id
                        )
                    if compensate:
                        await self._compensate_delivery(session, usvc)
                    await self._audit_delivery(
                        session,
                        usvc,
                        "service.delivery.failed",
                        meta={"error": str(exc)[:256]},
                    )
                    finished_op = await self._finish_delivery_operation(
                        session,
                        operation_id,
                        status=OperationStatus.FAILED,
                        error_code="delivery_failed",
                        error_message=str(exc),
                    )
                    await enqueue_trigger_event(
                        session,
                        "order.failed",
                        {
                            "order": {
                                "id": usvc.id,
                                "service_id": usvc.service_id,
                            },
                            "user": {"id": usvc.account_id},
                            "error": str(exc)[:256],
                        },
                        event_id=f"order:{usvc.id}:failed",
                    )
                order_event = {
                    "account_id": usvc.account_id,
                    "order_id": usvc.id,
                    "service_id": usvc.service_id,
                    "status": usvc.status,
                }
                await session.commit()
        except Exception:  # noqa: BLE001 - consumer retry/lease recovery must see this
            log.exception("failed to persist delivery failure usvc=%s", usvc_id)
            raise
        if order_event is not None:
            await publish_order_updated(
                self.vk,
                order_event["account_id"],
                order_event["order_id"],
                order_event["service_id"],
                order_event["status"],
            )
        if finished_op is not None:
            await publish_operation_updated(self.vk, finished_op)

    # --- истечение услуги --------------------------------------------------
    async def exec_svc_expire_split(
        self, sm: async_sessionmaker[AsyncSession], usvc_id: int
    ) -> None:
        """Истечение услуги: STOP Lua выполняется без открытой сессии."""
        plan = None
        bus = None
        try:
            async with sm() as session:
                row = await session.get(UserServicesModel, usvc_id)
                if row is None or row.status not in (
                    UsvcStatus.ACTIVE,
                    UsvcStatus.STOPPED,
                ):
                    return
                if row.expires_at is not None and row.expires_at > utc_now():
                    await schedule_service_expire(session, usvc_id, row.expires_at)
                    await session.commit()
                    return
                service = await session.get(ServiceModel, row.service_id)
                acc = await session.get(UserModel, row.account_id)
                if service is None:
                    return
                if service.delivery == Delivery.LUA and acc is not None:
                    mngr = await self._usvc_mngr(session)
                    issuer = get_issuer(
                        service.delivery,
                        session,
                        mngr.bus,
                        mngr.box,
                        dispatcher=mngr.dispatcher,
                    )
                    if isinstance(issuer, LuaService):
                        plan = await issuer.prepare_action(
                            row, service, acc, ServiceAction.STOP
                        )
                        bus = mngr.bus
        except Exception:  # noqa: BLE001 - expire still marks EXPIRED
            log.exception("expire prepare failed usvc=%s", usvc_id)
            plan = None
            bus = None

        res: dict | None = None
        if plan is not None and bus is not None:
            try:
                res = await bus.call(
                    "run_script",
                    plan.payload,
                    metric_label=plan.metric_label,
                )
            except Exception:  # noqa: BLE001 - stop is best-effort on expire
                log.exception("expire stop action failed usvc=%s", usvc_id)

        async with sm() as session:
            usvc = await session.scalar(
                select(UserServicesModel)
                .where(UserServicesModel.id == usvc_id)
                .with_for_update(of=UserServicesModel)
            )
            if usvc is None or usvc.status not in (
                UsvcStatus.ACTIVE,
                UsvcStatus.STOPPED,
            ):
                return
            acc = await session.get(UserModel, usvc.account_id)
            if plan is not None and res is not None:
                try:
                    LuaService.apply_action(
                        usvc, ServiceAction.STOP, res, plan.resolved_version
                    )
                except Exception:  # noqa: BLE001
                    log.exception("expire apply stop failed usvc=%s", usvc_id)
            usvc.status = UsvcStatus.EXPIRED
            await self._audit_expire(session, usvc, acc)
            await session.commit()
            await publish_order_updated(
                self.vk,
                usvc.account_id,
                usvc.id,
                usvc.service_id,
                usvc.status,
            )

    async def exec_svc_expire(self, session: AsyncSession, usvc_id: int) -> None:
        usvc = await session.scalar(
            select(UserServicesModel)
            .where(UserServicesModel.id == usvc_id)
            .with_for_update(of=UserServicesModel)
        )
        if usvc is None or usvc.status not in (UsvcStatus.ACTIVE, UsvcStatus.STOPPED):
            return
        if usvc.expires_at is not None and usvc.expires_at > utc_now():
            await schedule_service_expire(session, usvc_id, usvc.expires_at)
            return
        service = await session.get(ServiceModel, usvc.service_id)
        acc = await session.get(UserModel, usvc.account_id)
        mngr = await self._usvc_mngr(session)
        await mngr.expire(usvc, service, acc)
        await self._audit_expire(session, usvc, acc)

    async def _audit_expire(
        self, session: AsyncSession, usvc: UserServicesModel, acc: UserModel | None
    ) -> None:
        try:
            await audit(
                session,
                action="service.expire",
                actor_id=getattr(acc, "id", None),
                target_type="user_service",
                target_id=str(usvc.id),
                meta={"service_id": usvc.service_id},
            )
        except Exception:  # noqa: BLE001 — аудит не должен ломать задачу
            log.exception("billing-executor: Failed to record expiration audit")

    @staticmethod
    def _mark_check_error(
        payment: UserPaymentsModel, exc: Exception
    ) -> None:
        payment.private_data = {
            **(payment.private_data or {}),
            "check_result": "error",
            "check_error": str(exc)[:512],
        }

    async def _queue_recheck_review(
        self,
        session: AsyncSession,
        payment: UserPaymentsModel,
        *,
        reason: str,
        attempts: int,
        severity: str = "warning",
    ) -> None:
        payment.status = PayStatus.REVIEW
        payment.private_data = {
            **(payment.private_data or {}),
            "review_reason": reason,
        }
        await audit(
            session,
            action=f"payment.{reason}",
            target_type="payment",
            target_id=str(payment.id),
            result="warn",
            meta={"attempts": attempts, "provider": payment.provider},
        )
        from models.admin_tasks import AdminTasksMngr

        raw_error = (payment.private_data or {}).get("check_error")
        await AdminTasksMngr(session, vk=self.vk).open(
            task_type="payment_review",
            ref_type="payment",
            ref_id=payment.id,
            severity=severity,
            payload={"reason": reason},
            required_perm="purchases.review",
            last_error=str(raw_error)[:512] if raw_error else None,
        )

    # --- перепроверка платежа ----------------------------------------------
    async def exec_pay_recheck(self, session: AsyncSession, pay_id: int) -> None:
        payment = await session.get(UserPaymentsModel, pay_id)
        if payment is None or payment.status != PayStatus.PENDING:
            await self.vk.hdel(self.cfg.BILLING_ATTEMPTS_KEY, str(pay_id))
            return
        mngr = await self._pay_mngr(session)
        settings = self._settings_mngr(session)
        recheck_max = await settings.get_int(
            "billing.pay_recheck.max_attempts",
            self.cfg.BILLING_PAY_RECHECK_MAX,
        )
        recheck_interval = await settings.get_int(
            "billing.pay_recheck.interval_sec",
            self.cfg.BILLING_PAY_RECHECK_INTERVAL,
        )
        max_attempts = max(
            1, recheck_max or self.cfg.BILLING_PAY_RECHECK_MAX
        )
        interval = max(
            1, recheck_interval or self.cfg.BILLING_PAY_RECHECK_INTERVAL
        )
        try:
            check_supported = await mngr.supports_action(
                payment.provider, PayAction.CHECK
            )
        # 404 provider/script is a configuration error: retry/DLQ won't fix it,
        # so surface it to the operations queue. DB/network errors still retry.
        except HTTPException as exc:
            log.warning(
                "billing-executor: payment check capability failed pay_id=%s: %s",
                pay_id,
                exc.detail,
            )
            self._mark_check_error(payment, exc)
            await self._queue_recheck_review(
                session,
                payment,
                reason="check_error",
                attempts=0,
                severity="critical",
            )
            await self.vk.hdel(self.cfg.BILLING_ATTEMPTS_KEY, str(pay_id))
            return
        if not check_supported:
            await self._queue_recheck_review(
                session,
                payment,
                reason="check_unsupported",
                attempts=0,
                severity="critical",
            )
            await self.vk.hdel(self.cfg.BILLING_ATTEMPTS_KEY, str(pay_id))
            return
        try:
            payment = await mngr.recheck(payment)
        except Exception as exc:  # noqa: BLE001 - ошибка провайдера уходит в очередь
            log.exception(
                "billing-executor: payment recheck failed pay_id=%s", pay_id
            )
            self._mark_check_error(payment, exc)
        if payment.status != PayStatus.PENDING:
            await self.vk.hdel(self.cfg.BILLING_ATTEMPTS_KEY, str(pay_id))
            if (
                payment.status == PayStatus.PAID
                and payment.user_svc_id is not None
            ):
                usvc = await session.get(UserServicesModel, payment.user_svc_id)
                if usvc is not None and usvc.status == UsvcStatus.ACTIVE and usvc.expires_at:
                    await schedule_service_expire(session, usvc.id, usvc.expires_at)
                elif (
                    payment.target == PayTarget.SERVICE
                    and usvc is not None
                    and usvc.status in (UsvcStatus.PENDING, UsvcStatus.FAILED)
                    and not (usvc.private_data or {}).get("delivery_credit")
                ):
                    usvc.private_data = {
                        **(usvc.private_data or {}),
                        "charged_via": "payment",
                        "delivery_payment_id": payment.id,
                    }
                    await schedule_delivery(
                        session,
                        usvc.id,
                        utc_now(),
                        payload={"via": "payment", "payment_id": payment.id},
                        rearm=False,
                    )
            return

        attempts_n = await self.vk.hincrby(
            self.cfg.BILLING_ATTEMPTS_KEY, str(pay_id), 1
        )
        if attempts_n >= max_attempts:
            if (payment.private_data or {}).get("check_result") == "unpaid":
                await mngr.cancel_unpaid(payment)
                await audit(
                    session,
                    action="payment.unpaid_cancelled",
                    target_type="payment",
                    target_id=str(payment.id),
                    result="ok",
                    meta={"attempts": attempts_n},
                )
                await self.vk.hdel(self.cfg.BILLING_ATTEMPTS_KEY, str(pay_id))
                return
            reason = (
                "check_error"
                if (payment.private_data or {}).get("check_result") == "error"
                else "recheck_exhausted"
            )
            await self._queue_recheck_review(
                session,
                payment,
                reason=reason,
                attempts=attempts_n,
                severity="critical" if reason == "check_error" else "warning",
            )
            await self.vk.hdel(self.cfg.BILLING_ATTEMPTS_KEY, str(pay_id))
        else:
            nxt = utc_now() + timedelta(seconds=interval)
            await schedule_payment_recheck(session, pay_id, nxt)

    async def exec_pay_recheck_split(
        self, sm: async_sessionmaker[AsyncSession], pay_id: int
    ) -> None:
        """Периодический recheck без Lua под открытой DB-сессией."""
        from services.operation_flows import _apply_recheck_result, _prepare_recheck

        attempts_key = self.cfg.BILLING_ATTEMPTS_KEY
        max_attempts = 1
        interval = 300
        prepare_error: Exception | None = None
        missing_capability = False
        payload: dict | None = None
        metric: str | None = None
        version = 0
        bus = None

        async with sm() as session:
            payment = await session.get(UserPaymentsModel, pay_id)
            if payment is None or payment.status != PayStatus.PENDING:
                await self.vk.hdel(attempts_key, str(pay_id))
                return
            mngr = await self._pay_mngr(session)
            settings = self._settings_mngr(session)
            recheck_max = await settings.get_int(
                "billing.pay_recheck.max_attempts",
                self.cfg.BILLING_PAY_RECHECK_MAX,
            )
            recheck_interval = await settings.get_int(
                "billing.pay_recheck.interval_sec",
                self.cfg.BILLING_PAY_RECHECK_INTERVAL,
            )
            max_attempts = max(1, recheck_max or self.cfg.BILLING_PAY_RECHECK_MAX)
            interval = max(1, recheck_interval or self.cfg.BILLING_PAY_RECHECK_INTERVAL)
            try:
                supported = await mngr.supports_action(
                    payment.provider, PayAction.CHECK
                )
            except HTTPException as exc:
                self._mark_check_error(payment, exc)
                await self._queue_recheck_review(
                    session,
                    payment,
                    reason="check_error",
                    attempts=0,
                    severity="critical",
                )
                await session.commit()
                await self.vk.hdel(attempts_key, str(pay_id))
                return
            if not supported:
                missing_capability = True
            else:
                try:
                    _pay, payload, metric, extra = await _prepare_recheck(
                        self, session, pay_id
                    )
                    bus, version = extra
                except HTTPException as exc:
                    prepare_error = exc
                except Exception:
                    raise
            if missing_capability:
                await self._queue_recheck_review(
                    session,
                    payment,
                    reason="check_unsupported",
                    attempts=0,
                    severity="critical",
                )
                await session.commit()
                await self.vk.hdel(attempts_key, str(pay_id))
                return
            if prepare_error is not None:
                self._mark_check_error(payment, prepare_error)
                await self._queue_recheck_review(
                    session,
                    payment,
                    reason="check_error",
                    attempts=0,
                    severity="critical",
                )
                await session.commit()
                await self.vk.hdel(attempts_key, str(pay_id))
                return

        lua_error: Exception | None = None
        res: dict | None = None
        if payload is not None and bus is not None:
            try:
                res = await bus.call("run_script", payload, metric_label=metric)
            except Exception as exc:  # noqa: BLE001 - provider check error
                log.exception("billing-executor: payment recheck failed pay_id=%s", pay_id)
                lua_error = exc

        async with sm() as session:
            payment = await session.scalar(
                select(UserPaymentsModel)
                .where(UserPaymentsModel.id == pay_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if payment is None or payment.status != PayStatus.PENDING:
                await self.vk.hdel(attempts_key, str(pay_id))
                return
            mngr = await self._pay_mngr(session)
            if lua_error is not None:
                self._mark_check_error(payment, lua_error)
            elif res is not None:
                priv = dict(res.get("private") or {})
                await _apply_recheck_result(
                    self, session, payment, priv, res, version, mngr=mngr
                )
            if payment.status != PayStatus.PENDING:
                await self.vk.hdel(attempts_key, str(pay_id))
                if payment.status == PayStatus.PAID and payment.user_svc_id is not None:
                    usvc = await session.get(UserServicesModel, payment.user_svc_id)
                    if (
                        usvc is not None
                        and usvc.status == UsvcStatus.ACTIVE
                        and usvc.expires_at
                    ):
                        await schedule_service_expire(
                            session, usvc.id, usvc.expires_at
                        )
                await session.commit()
                from services.operation_flows import _publish_payment_updated

                await _publish_payment_updated(self, payment)
                return

            attempts_n = await self.vk.hincrby(
                attempts_key, str(pay_id), 1
            )
            if attempts_n >= max_attempts:
                if (payment.private_data or {}).get("check_result") == "unpaid":
                    await mngr.cancel_unpaid(payment)
                    await audit(
                        session,
                        action="payment.unpaid_cancelled",
                        target_type="payment",
                        target_id=str(payment.id),
                        result="ok",
                        meta={"attempts": attempts_n},
                    )
                    await self.vk.hdel(attempts_key, str(pay_id))
                    await session.commit()
                    from services.operation_flows import _publish_payment_updated

                    await _publish_payment_updated(self, payment)
                    return
                reason = (
                    "check_error"
                    if (payment.private_data or {}).get("check_result") == "error"
                    else "recheck_exhausted"
                )
                await self._queue_recheck_review(
                    session,
                    payment,
                    reason=reason,
                    attempts=attempts_n,
                    severity="critical" if reason == "check_error" else "warning",
                )
                await self.vk.hdel(attempts_key, str(pay_id))
                await session.commit()
                from services.operation_flows import _publish_payment_updated

                await _publish_payment_updated(self, payment)
                return
            await schedule_payment_recheck(
                session, pay_id, utc_now() + timedelta(seconds=interval)
            )
            await session.commit()

    # --- повтор проваленной выдачи услуги ----------------------------------
    def _settings_mngr(self, session: AsyncSession) -> SystemSettingsMngr:
        return SystemSettingsMngr(
            session, self.vk, make_secbox(self.cfg), self.cfg.SETTINGS_CACHE_TTL
        )

    async def _delivery_limits(self, session: AsyncSession) -> tuple[int, int]:
        settings = self._settings_mngr(session)
        max_attempts = await settings.get_int(
            "orders.delivery.max_attempts", _DELIVERY_MAX_ATTEMPTS
        )
        backoff = await settings.get_int(
            "orders.delivery.retry_backoff_sec", _DELIVERY_BACKOFF_SEC
        )
        return (
            max_attempts or _DELIVERY_MAX_ATTEMPTS,
            backoff or _DELIVERY_BACKOFF_SEC,
        )

    async def exec_delivery_retry(self, session: AsyncSession, usvc_id: int) -> None:
        row = await session.get(UserServicesModel, usvc_id)
        if (
            row is None
            or row.status != UsvcStatus.FAILED
            or (row.private_data or {}).get("delivery_credit")
        ):
            return
        acc = await lock_account(session, row.account_id)
        usvc = await session.get(UserServicesModel, usvc_id, populate_existing=True, with_for_update=True)
        if (
            usvc is None
            or usvc.status != UsvcStatus.FAILED
            or acc is None
            or (usvc.private_data or {}).get("delivery_credit")
        ):
            return
        max_attempts, backoff = await self._delivery_limits(session)

        if usvc.delivery_attempts < max_attempts:
            service = await session.get(ServiceModel, usvc.service_id)
            if service is None:
                return
            mngr = await self._usvc_mngr(session)
            await mngr.deliver(usvc, service, acc)
            if usvc.status == UsvcStatus.ACTIVE:
                if usvc.expires_at is not None:
                    await schedule_service_expire(session, usvc.id, usvc.expires_at)
                await self._audit_delivery(session, usvc, "service.delivery.recovered")
                return
            if usvc.delivery_attempts < max_attempts:
                nxt = utc_now() + timedelta(seconds=backoff)
                await schedule_delivery_retry(session, usvc_id, nxt)
                return

        await self._compensate_delivery(session, usvc)

    # --- истечение резерва промокода ---------------------------------------
    async def exec_promo_expire(
        self, session: AsyncSession, reservation_id: int
    ) -> None:
        """Освободить промокод, если заказ так и не был оплачен."""
        from models.promo_codes import PromoCodesModel
        from models.promo_reservation import PromoReservationsModel

        row = await session.get(PromoReservationsModel, reservation_id)
        if row is None:
            return
        promo = await session.scalar(
            select(PromoCodesModel)
            .where(PromoCodesModel.id == row.promocode_id)
            .with_for_update()
        )
        row = await session.scalar(
            select(PromoReservationsModel)
            .where(PromoReservationsModel.id == reservation_id)
            .with_for_update()
        )
        if row is None:
            return
        if row.expires_at > utc_now():
            await schedule_promo_reservation_expire(session, row.id, row.expires_at)
            return
        await session.delete(row)
        if promo is not None and (promo.used_count or 0) > 0:
            promo.used_count -= 1
        await audit(
            session,
            action="promo.reservation_expired",
            target_type="promo_reservation",
            target_id=str(reservation_id),
            result="ok",
            meta={"promocode_id": row.promocode_id, "order_id": row.order_id},
        )

    # --- асинхронный провижининг (poll) ------------------------------------
    async def exec_svc_provision_poll_split(
        self, sm: async_sessionmaker[AsyncSession], usvc_id: int
    ) -> None:
        """Poll провижининга: Lua выполняется без удержания БД/lock'ов."""
        plan = None
        bus = None
        poll_action = ServiceAction.POLL
        attempts = 0
        max_attempts = 20
        interval = 15
        backoff = "fixed"
        timeout = False
        failure: Exception | None = None

        try:
            async with sm() as session:
                row = await session.get(UserServicesModel, usvc_id)
                if row is None or row.status != UsvcStatus.PROVISIONING:
                    return
                acc = await session.get(UserModel, row.account_id)
                service = await session.get(ServiceModel, row.service_id)
                if service is None:
                    return
                priv = dict(row.private_data or {})
                poll_cfg = dict(priv.get("_provisioning") or {})
                attempts = int(poll_cfg.get("attempts", 0))
                max_attempts = int(poll_cfg.get("max_attempts", 20))
                interval = max(5, min(int(poll_cfg.get("interval_sec", 15)), 300))
                backoff = str(poll_cfg.get("backoff", "fixed"))
                poll_action = str(poll_cfg.get("action") or ServiceAction.POLL)
                deadline_raw = poll_cfg.get("deadline_at")
                if isinstance(deadline_raw, str):
                    try:
                        dl = datetime.fromisoformat(deadline_raw)
                        if dl.tzinfo is None:
                            dl = dl.replace(tzinfo=timezone.utc)
                        timeout = utc_now() >= dl
                    except ValueError:
                        timeout = False
                if attempts >= max_attempts:
                    timeout = True
                if not timeout and service.delivery == Delivery.LUA and acc is not None:
                    mngr = await self._usvc_mngr(session)
                    issuer = get_issuer(
                        service.delivery,
                        session,
                        mngr.bus,
                        mngr.box,
                        dispatcher=mngr.dispatcher,
                    )
                    if isinstance(issuer, LuaService):
                        plan = await issuer.prepare_action(
                            row, service, acc, poll_action
                        )
                        bus = mngr.bus
                    else:
                        failure = RuntimeError("lua issuer unavailable")
                elif not timeout and service.delivery != Delivery.LUA:
                    failure = RuntimeError("lifecycle actions are not supported for this service")
        except Exception as exc:  # noqa: BLE001 - poll failure completes as failed
            log.exception("provision poll prepare failed usvc=%s", usvc_id)
            failure = exc

        res: dict | None = None
        if failure is None and not timeout and plan is not None and bus is not None:
            try:
                res = await bus.call(
                    "run_script",
                    plan.payload,
                    metric_label=plan.metric_label,
                )
            except Exception as exc:  # noqa: BLE001
                log.exception("provision poll Lua failed usvc=%s", usvc_id)
                failure = exc

        trigger_ctx = None
        async with sm() as session:
            row = await session.get(UserServicesModel, usvc_id)
            if row is None or row.status != UsvcStatus.PROVISIONING:
                return
            acc = await lock_account(session, row.account_id)
            usvc = await session.scalar(
                select(UserServicesModel)
                .where(UserServicesModel.id == usvc_id)
                .with_for_update()
            )
            if (
                usvc is None
                or usvc.status != UsvcStatus.PROVISIONING
                or acc is None
            ):
                return
            mngr = await self._usvc_mngr(session)
            service = await session.get(ServiceModel, usvc.service_id)
            if service is None:
                return
            delivery_op_id = (usvc.private_data or {}).get("_delivery_operation_id")
            finished_op = None

            if timeout:
                priv = dict(usvc.private_data or {})
                priv.pop("_provisioning", None)
                usvc.private_data = priv
                usvc.status = UsvcStatus.FAILED
                usvc.error = "provisioning timed out"
                await self._compensate_delivery(session, usvc)
                await self._audit_delivery(
                    session,
                    usvc,
                    "service.provisioning.timeout",
                    meta={"attempts": attempts},
                )
                finished_op = await self._finish_delivery_operation(
                    session,
                    delivery_op_id,
                    status=OperationStatus.FAILED,
                    error_code="provisioning_timeout",
                    error_message=usvc.error,
                )
                await session.commit()
                await publish_order_updated(
                    self.vk,
                    usvc.account_id,
                    usvc.id,
                    usvc.service_id,
                    usvc.status,
                )
                if finished_op is not None:
                    await publish_operation_updated(self.vk, finished_op)
                return
            if failure is not None or plan is None or res is None:
                priv = dict(usvc.private_data or {})
                priv.pop("_provisioning", None)
                usvc.private_data = priv
                usvc.status = UsvcStatus.FAILED
                usvc.error = str(failure or "provisioning failed")[:512]
                await self._compensate_delivery(session, usvc)
                await self._audit_delivery(
                    session,
                    usvc,
                    "service.provisioning.failed",
                    meta={"error": usvc.error},
                )
                finished_op = await self._finish_delivery_operation(
                    session,
                    delivery_op_id,
                    status=OperationStatus.FAILED,
                    error_code="provisioning_failed",
                    error_message=usvc.error,
                )
                await session.commit()
                await publish_order_updated(
                    self.vk,
                    usvc.account_id,
                    usvc.id,
                    usvc.service_id,
                    usvc.status,
                )
                if finished_op is not None:
                    await publish_operation_updated(self.vk, finished_op)
                return

            try:
                LuaService.apply_action(
                    usvc, poll_action, res, plan.resolved_version
                )
            except Exception as exc:  # noqa: BLE001 - terminal poll failure
                failure = exc
            if failure is not None:
                priv = dict(usvc.private_data or {})
                priv.pop("_provisioning", None)
                usvc.private_data = priv
                usvc.status = UsvcStatus.FAILED
                usvc.error = str(failure)[:512]
                await self._compensate_delivery(session, usvc)
                await self._audit_delivery(
                    session,
                    usvc,
                    "service.provisioning.failed",
                    meta={"error": usvc.error},
                )
                finished_op = await self._finish_delivery_operation(
                    session,
                    delivery_op_id,
                    status=OperationStatus.FAILED,
                    error_code="provisioning_failed",
                    error_message=usvc.error,
                )
                await session.commit()
                await publish_order_updated(
                    self.vk,
                    usvc.account_id,
                    usvc.id,
                    usvc.service_id,
                    usvc.status,
                )
                if finished_op is not None:
                    await publish_operation_updated(self.vk, finished_op)
                return
            if usvc.status == UsvcStatus.PROVISIONING:
                p_after = dict(usvc.private_data or {})
                cfg_after = dict(p_after.get("_provisioning") or {})
                next_attempts = attempts + 1
                cfg_after["attempts"] = next_attempts
                p_after["_provisioning"] = cfg_after
                usvc.private_data = p_after
                base_interval = max(
                    5, min(int(cfg_after.get("interval_sec", interval)), 300)
                )
                delay = (
                    min(base_interval * (2 ** min(next_attempts, 5)), 300)
                    if backoff == "exponential"
                    else base_interval
                )
                await schedule_provision_poll(
                    session, usvc.id, utc_now() + timedelta(seconds=delay)
                )
            elif usvc.status == UsvcStatus.ACTIVE:
                usvc.delivered_at = utc_now()
                usvc.error = None
                mngr._apply_default_expiry(usvc)
                await mngr._credit_referral(acc, service, usvc.price)
                if usvc.expires_at is not None:
                    await schedule_service_expire(
                        session, usvc.id, usvc.expires_at
                    )
                await self._audit_delivery(
                    session,
                    usvc,
                    "service.provisioning.completed",
                    meta={"attempts": attempts + 1},
                )
                trigger_ctx = {
                    "order": {"id": usvc.id, "service_id": service.id},
                    "user": {"id": acc.id, "login": acc.login},
                    "service": {"id": service.id, "status": usvc.status},
                }
                finished_op = await self._finish_delivery_operation(
                    session,
                    delivery_op_id,
                    status=OperationStatus.SUCCEEDED,
                    result_payload={
                        "order_id": usvc.id,
                        "status": usvc.status,
                        "service_id": service.id,
                    },
                )
            elif usvc.status == UsvcStatus.FAILED:
                p_after = dict(usvc.private_data or {})
                p_after.pop("_provisioning", None)
                usvc.private_data = p_after
                await self._compensate_delivery(session, usvc)
                await self._audit_delivery(
                    session,
                    usvc,
                    "service.provisioning.failed",
                    meta={"attempts": attempts + 1, "error": usvc.error},
                )
                finished_op = await self._finish_delivery_operation(
                    session,
                    delivery_op_id,
                    status=OperationStatus.FAILED,
                    error_code="provisioning_failed",
                    error_message=usvc.error,
                )
            if trigger_ctx is not None:
                await enqueue_trigger_event(
                    session,
                    "service.delivered",
                    trigger_ctx,
                    event_id=f"svc:{usvc.id}:provisioned",
                )
            await session.commit()
            if usvc.status != UsvcStatus.PROVISIONING:
                await publish_order_updated(
                    self.vk,
                    usvc.account_id,
                    usvc.id,
                    usvc.service_id,
                    usvc.status,
                )
            if finished_op is not None:
                await publish_operation_updated(self.vk, finished_op)

    async def exec_svc_provision_poll(self, session: AsyncSession, usvc_id: int) -> None:
        row = await session.get(UserServicesModel, usvc_id)
        if row is None or row.status != UsvcStatus.PROVISIONING:
            return
        acc = await lock_account(session, row.account_id)
        usvc = await session.get(UserServicesModel, usvc_id, populate_existing=True, with_for_update=True)
        if usvc is None or usvc.status != UsvcStatus.PROVISIONING or acc is None:
            return

        priv = dict(usvc.private_data or {})
        poll_cfg = dict(priv.get("_provisioning") or {})
        attempts = int(poll_cfg.get("attempts", 0))
        max_attempts = int(poll_cfg.get("max_attempts", 20))
        interval = max(5, min(int(poll_cfg.get("interval_sec", 15)), 300))
        backoff = str(poll_cfg.get("backoff", "fixed"))
        poll_action = str(poll_cfg.get("action") or ServiceAction.POLL)

        deadline_raw = poll_cfg.get("deadline_at")
        deadline_exceeded = False
        if isinstance(deadline_raw, str):
            try:
                dl = datetime.fromisoformat(deadline_raw)
                if dl.tzinfo is None:
                    dl = dl.replace(tzinfo=timezone.utc)
                deadline_exceeded = utc_now() >= dl
            except ValueError:
                deadline_exceeded = False

        if attempts >= max_attempts or deadline_exceeded:
            priv.pop("_provisioning", None)
            usvc.private_data = priv
            usvc.status = UsvcStatus.FAILED
            usvc.error = "provisioning timed out"
            await self._compensate_delivery(session, usvc)
            await self._audit_delivery(
                session, usvc, "service.provisioning.timeout", meta={"attempts": attempts}
            )
            return

        service = await session.get(ServiceModel, usvc.service_id)
        if service is None:
            return

        mngr = await self._usvc_mngr(session)
        try:
            await mngr.run_action(usvc, service, acc, poll_action)
        except Exception as exc:  # noqa: BLE001
            p_after = dict(usvc.private_data or {})
            p_after.pop("_provisioning", None)
            usvc.private_data = p_after
            usvc.status = UsvcStatus.FAILED
            usvc.error = str(exc)[:512]
            await self._compensate_delivery(session, usvc)
            await self._audit_delivery(
                session, usvc, "service.provisioning.failed", meta={"error": usvc.error}
            )
            return

        if usvc.status == UsvcStatus.PROVISIONING:
            p_after = dict(usvc.private_data or {})
            cfg_after = dict(p_after.get("_provisioning") or poll_cfg)
            next_attempts = attempts + 1
            cfg_after["attempts"] = next_attempts
            p_after["_provisioning"] = cfg_after
            usvc.private_data = p_after

            base_interval = max(5, min(int(cfg_after.get("interval_sec", interval)), 300))
            delay = (
                min(base_interval * (2 ** min(next_attempts, 5)), 300)
                if backoff == "exponential"
                else base_interval
            )
            await schedule_provision_poll(
                session, usvc.id, utc_now() + timedelta(seconds=delay)
            )
            return

        if usvc.status == UsvcStatus.ACTIVE:
            usvc.delivered_at = utc_now()
            usvc.error = None
            mngr._apply_default_expiry(usvc)
            await mngr._credit_referral(acc, service, usvc.price)
            if usvc.expires_at is not None:
                await schedule_service_expire(session, usvc.id, usvc.expires_at)
            await self._audit_delivery(
                session, usvc, "service.provisioning.completed", meta={"attempts": attempts + 1}
            )
        elif usvc.status == UsvcStatus.FAILED:
            p_after = dict(usvc.private_data or {})
            p_after.pop("_provisioning", None)
            usvc.private_data = p_after
            await self._compensate_delivery(session, usvc)
            await self._audit_delivery(
                session,
                usvc,
                "service.provisioning.failed",
                meta={"attempts": attempts + 1, "error": usvc.error},
            )

    # --- отложенная смена конфигурации (reconfigure) ----------------------
    async def exec_svc_apply_config_split(
        self, sm: async_sessionmaker[AsyncSession], usvc_id: int
    ) -> None:
        """Reconfigure: Lua выполняется вне транзакции, затем swap конфига."""
        plan = None
        bus = None
        new_cfg: dict | None = None
        try:
            async with sm() as session:
                row = await session.get(UserServicesModel, usvc_id)
                if row is None or row.pending_order_config is None:
                    return
                if row.status in (
                    UsvcStatus.CANCELLED,
                    UsvcStatus.EXPIRED,
                    UsvcStatus.FAILED,
                ):
                    return
                service = await session.get(ServiceModel, row.service_id)
                acc = await session.get(UserModel, row.account_id)
                if service is None or acc is None:
                    return
                old_cfg = dict(row.order_config or {})
                new_cfg = dict(row.pending_order_config or {})
                row._reconfigure_ctx = {"old_config": old_cfg, "new_config": new_cfg}
                if service.delivery == Delivery.LUA:
                    mngr = await self._usvc_mngr(session)
                    issuer = get_issuer(
                        service.delivery,
                        session,
                        mngr.bus,
                        mngr.box,
                        dispatcher=mngr.dispatcher,
                    )
                    if isinstance(issuer, LuaService):
                        plan = await issuer.prepare_action(
                            row, service, acc, ServiceAction.RECONFIGURE
                        )
                        bus = mngr.bus
        except Exception:  # noqa: BLE001 - retry through scheduled task
            log.exception("apply_config prepare failed usvc=%s", usvc_id)
            raise

        res: dict | None = None
        if plan is not None and bus is not None:
            try:
                res = await bus.call(
                    "run_script",
                    plan.payload,
                    metric_label=plan.metric_label,
                )
            except Exception:  # noqa: BLE001 - retry through scheduled task
                log.exception("apply_config Lua failed usvc=%s", usvc_id)
                raise

        trigger_ctx = None
        async with sm() as session:
            row = await session.get(UserServicesModel, usvc_id)
            if row is None or row.pending_order_config is None or new_cfg is None:
                return
            if row.status in (
                UsvcStatus.CANCELLED,
                UsvcStatus.EXPIRED,
                UsvcStatus.FAILED,
            ):
                return
            acc = await lock_account(session, row.account_id)
            usvc = await session.scalar(
                select(UserServicesModel)
                .where(UserServicesModel.id == usvc_id)
                .with_for_update()
            )
            if (
                usvc is None
                or usvc.pending_order_config is None
                or acc is None
            ):
                return
            if usvc.status in (
                UsvcStatus.CANCELLED,
                UsvcStatus.EXPIRED,
                UsvcStatus.FAILED,
            ):
                return
            if dict(usvc.pending_order_config or {}) != new_cfg:
                return
            service = await session.get(ServiceModel, usvc.service_id)
            if service is None:
                return
            if plan is not None and res is not None:
                LuaService.apply_action(
                    usvc, ServiceAction.RECONFIGURE, res, plan.resolved_version
                )
            usvc.order_config = new_cfg
            usvc.pending_order_config = None
            usvc.pending_apply_at = None
            await self._audit_delivery(session, usvc, "service.config.applied")
            trigger_ctx = {
                "order": {"id": usvc.id, "service_id": service.id},
                "user": {"id": acc.id, "login": acc.login},
            }
            if trigger_ctx is not None:
                await enqueue_trigger_event(
                    session,
                    "service.config.applied",
                    trigger_ctx,
                    event_id=f"cfg:{usvc.id}:applied",
                )
            await session.commit()

    async def exec_svc_apply_config(self, session: AsyncSession, usvc_id: int) -> None:
        row = await session.get(UserServicesModel, usvc_id)
        if row is None or row.pending_order_config is None:
            return
        if row.status in (UsvcStatus.CANCELLED, UsvcStatus.EXPIRED, UsvcStatus.FAILED):
            return
        acc = await lock_account(session, row.account_id)
        usvc = await session.get(UserServicesModel, usvc_id, populate_existing=True, with_for_update=True)
        if (
            usvc is None
            or usvc.pending_order_config is None
            or acc is None
            or usvc.status in (UsvcStatus.CANCELLED, UsvcStatus.EXPIRED, UsvcStatus.FAILED)
        ):
            return

        service = await session.get(ServiceModel, usvc.service_id)
        if service is None:
            return

        old_cfg = dict(usvc.order_config or {})
        new_cfg = dict(usvc.pending_order_config or {})
        usvc._reconfigure_ctx = {"old_config": old_cfg, "new_config": new_cfg}

        mngr = await self._usvc_mngr(session)
        try:
            await mngr.run_action(usvc, service, acc, ServiceAction.RECONFIGURE)
        except NotImplementedError:
            pass
        except Exception as exc:  # noqa: BLE001
            await self._audit_delivery(
                session, usvc, "service.config.apply_failed", meta={"error": str(exc)[:256]}
            )
            raise

        usvc.order_config = new_cfg
        usvc.pending_order_config = None
        usvc.pending_apply_at = None
        await self._audit_delivery(session, usvc, "service.config.applied")
        await enqueue_trigger_event(
            session,
            "service.config.applied",
            {
                "order": {"id": usvc.id, "service_id": service.id},
                "user": {"id": acc.id, "login": acc.login},
            },
            event_id=f"cfg:{usvc.id}:applied",
        )

    # --- автопродление с баланса ------------------------------------------
    async def exec_svc_auto_renew_split(
        self, sm: async_sessionmaker[AsyncSession], usvc_id: int
    ) -> None:
        """Accept auto-renew: charge balance and enqueue service.auto_renew operation."""
        from services.lifecycle_pricing import assert_renew_allowed, resolve_renew_quote

        async with sm() as session:
            row = await session.get(UserServicesModel, usvc_id)
            if row is None or not getattr(row, "auto_renew", False):
                return
            acc = await lock_account(session, row.account_id)
            usvc = await session.get(
                UserServicesModel,
                usvc_id,
                populate_existing=True,
                with_for_update=True,
            )
            if usvc is None or acc is None or not getattr(usvc, "auto_renew", False):
                return
            if usvc.status != UsvcStatus.ACTIVE:
                return

            service = await session.get(ServiceModel, usvc.service_id)
            if service is None:
                return
            settings = dict(getattr(service, "settings", None) or {})
            if not settings.get("allow_auto_renew", False):
                return

            from models.operations import OperationModel

            active = await session.scalar(
                select(OperationModel).where(
                    OperationModel.target_type == "user_service",
                    OperationModel.target_id == usvc.id,
                    OperationModel.status.in_(OperationStatus.ACTIVE),
                )
            )
            if active is not None:
                await self._audit_delivery(
                    session,
                    usvc,
                    "service.auto_renew.skipped",
                    meta={"reason": "operation_in_progress", "operation_id": active.id},
                )
                await session.commit()
                return

            tier_code = None
            components = None
            if isinstance(usvc.pending_order_config, dict):
                t = usvc.pending_order_config.get("tier")
                if isinstance(t, dict):
                    tier_code = t.get("code")
                c = usvc.pending_order_config.get("components")
                if isinstance(c, dict):
                    components = {
                        k: (v.get("value") if isinstance(v, dict) and "value" in v else v)
                        for k, v in c.items()
                    }

            try:
                quote = resolve_renew_quote(
                    usvc, service, tier_code=tier_code, components=components
                )
                assert_renew_allowed(usvc, service, duration_sec=quote.duration)
            except HTTPException as exc:
                usvc.auto_renew_last_error = str(exc.detail)[:256]
                await session.commit()
                return

            allow_bonus = bool(settings.get("allow_promotions", True))
            full_bonus_only = bool(settings.get("full_bonus_only", False))
            try:
                charged_bonus, charged_balance = UserServicesMngr._charge(
                    acc,
                    quote.price,
                    allow_bonus=allow_bonus,
                    full_bonus_only=full_bonus_only,
                )
            except HTTPException:
                usvc.auto_renew_last_error = "insufficient_balance"
                usvc.auto_renew_attempts = int(
                    getattr(usvc, "auto_renew_attempts", 0) or 0
                ) + 1
                now = utc_now()
                if (
                    usvc.auto_renew_attempts == 1
                    and usvc.expires_at is not None
                    and (usvc.expires_at - now).total_seconds() > 3600 + 120
                ):
                    await schedule_auto_renew(
                        session, usvc.id, usvc.expires_at - timedelta(hours=1)
                    )
                await self._audit_delivery(
                    session,
                    usvc,
                    "service.auto_renew.failed",
                    meta={"reason": "insufficient_balance", "price": str(quote.price)},
                )
                await enqueue_trigger_event(
                    session,
                    "service.auto_renew.failed",
                    {
                        "order": {"id": usvc.id, "service_id": service.id},
                        "reason": "insufficient_balance",
                        "price": str(quote.price),
                        "user": {"id": acc.id, "login": acc.login},
                    },
                    event_id=(
                        f"svc:{usvc.id}:autorenew:failed:"
                        f"{usvc.auto_renew_attempts}"
                    ),
                )
                await session.commit()
                return

            try:
                op, created = await create_operation(
                    session,
                    account_id=usvc.account_id,
                    actor_id=None,
                    kind=OperationKind.SERVICE_AUTO_RENEW,
                    target_type="user_service",
                    target_id=usvc.id,
                    request_payload={
                        "source": "balance",
                        "service_id": service.id,
                        "duration": quote.duration,
                        "price": str(quote.price),
                        "charged_bonus": str(charged_bonus),
                        "charged_balance": str(charged_balance),
                        "via": "auto_renew",
                    },
                )
            except HTTPException as exc:
                if exc.status_code == 409:
                    await self._audit_delivery(
                        session,
                        usvc,
                        "service.auto_renew.skipped",
                        meta={"reason": "operation_conflict"},
                    )
                    await session.commit()
                    return
                raise
            if created:
                await enqueue_operation_task(
                    session, op, payload={"user_svc_id": usvc.id}
                )
            await session.commit()

    async def _compensate_delivery(
        self, session: AsyncSession, usvc: UserServicesModel
    ) -> None:
        locked = (
            await session.get(UserServicesModel, usvc.id, populate_existing=True, with_for_update=True)
            if hasattr(session, "get")
            else None
        )
        if locked is not None:
            usvc = locked
        private = usvc.private_data or {}
        if private.get("delivery_credit"):
            return

        service = await session.get(ServiceModel, usvc.service_id)
        settings = self._settings_mngr(session)
        policy_key = (
            "keys.shortage.policy"
            if service is not None and service.delivery == "key"
            else "orders.delivery.failure_policy"
        )
        policy = str(await settings.get(policy_key, "balance") or "balance").strip().lower()
        if policy not in {"balance", "review", "refund"}:
            policy = "balance"
        if private.get("charged_via") == "payment" and policy == "balance":
            policy = "review"
        if (
            service is not None
            and getattr(service, "delivery", None) == Delivery.KEY
        ):
            from models.service_keys import ServiceKeysMngr
            from services.key_stock import schedule_stock_invalidation

            affected = await ServiceKeysMngr(session, make_secbox(self.cfg)).release_for_order(
                usvc.id
            )
            for service_id, pool_key in affected:
                schedule_stock_invalidation(session, self.vk, service_id, pool_key)

        if policy in {"review", "refund"}:
            usvc.private_data = {
                **private,
                "delivery_credit": {
                    "amount": "0",
                    "bonus": "0",
                    "balance": "0",
                    "mode": policy,
                    "reason": "delivery_failed",
                    "at": utc_now().isoformat(),
                },
            }
            await session.flush()
            await self._audit_delivery(
                session,
                usvc,
                (
                    "service.delivery.refund_required"
                    if policy == "refund"
                    else "service.delivery.review_required"
                ),
                meta={"attempts": usvc.delivery_attempts},
            )
            from models.admin_tasks import AdminTasksMngr

            delivery_error = getattr(usvc, "error", None) or private.get("delivery_error")
            await AdminTasksMngr(session, vk=self.vk).open(
                task_type=(
                    "delivery_refund_required"
                    if policy == "refund"
                    else "delivery_review"
                ),
                ref_type="user_service",
                ref_id=usvc.id,
                severity="critical",
                required_perm=(
                    "purchases.refund" if policy == "refund" else "orders.create"
                ),
                payload={
                    "service_id": usvc.service_id,
                    "price": str(usvc.price),
                    "attempts": usvc.delivery_attempts,
                },
                last_error=(
                    str(delivery_error)[:512] if delivery_error else None
                ),
            )
            return

        acc = await lock_account(session, usvc.account_id)
        if acc is None or usvc.price <= 0:
            return
        charged_bonus = Decimal(str(private.get("charged_bonus", "0")))
        charged_balance = Decimal(str(private.get("charged_balance", "0")))
        if charged_bonus > 0 or charged_balance > 0:
            if hasattr(acc, "bonus_balance"):
                acc.bonus_balance += charged_bonus
            acc.balance += charged_balance
        else:
            acc.balance += usvc.price
        usvc.private_data = {
            **private,
            "delivery_credit": {
                "amount": str(usvc.price),
                "bonus": str(charged_bonus),
                "balance": str(
                    charged_balance
                    if (charged_bonus > 0 or charged_balance > 0)
                    else usvc.price
                ),
                "mode": "balance",
                "at": utc_now().isoformat(),
            },
        }
        await session.flush()
        await self._audit_delivery(
            session,
            usvc,
            "service.delivery.credited",
            meta={"amount": str(usvc.price), "attempts": usvc.delivery_attempts},
        )

    async def _audit_delivery(
        self,
        session: AsyncSession,
        usvc: UserServicesModel,
        action: str,
        meta: dict | None = None,
    ) -> None:
        try:
            await audit(
                session,
                action=action,
                actor_id=usvc.account_id,
                target_type="user_service",
                target_id=str(usvc.id),
                meta={"service_id": usvc.service_id, **(meta or {})},
            )
        except Exception:  # noqa: BLE001
            log.exception("billing-executor: failed to record %s audit", action)

    # --- дедлайн подтверждения кандидата медиа ----------------------------
    async def exec_media_expire(
        self, session: AsyncSession, media_id: int
    ) -> list[tuple[str, list[str]]]:
        """Удалить неподтверждённого кандидата медиа.

        Возвращает список ``(backend, keys)``, который вызывающий код должен
        поставить в ``MediaBus.enqueue_delete`` строго после ``session.commit()``.
        """
        mngr = SystemMediaMngr(session)
        media = await mngr.by_id(media_id)
        if media is None:
            return []
        is_avatar = await session.scalar(
            select(UserModel.id).where(UserModel.avatar_media_id == media_id).limit(1)
        )
        if is_avatar is not None:
            await mngr.confirm(media)
            return []
        backend = media.backend
        keys = all_storage_keys(media)
        await mngr.delete(media)
        log.info("billing-executor: unconfirmed avatar candidate media=%s expired", media_id)
        return [(backend, keys)]

    # --- периодические cron-задачи от scheduler ----------------------------
    async def exec_cron_media_cleanup(
        self, session: AsyncSession
    ) -> list[tuple[str, list[str]]]:
        settings = SystemSettingsMngr(
            session, self.vk, make_secbox(self.cfg), self.cfg.SETTINGS_CACHE_TTL
        )
        grace = await settings.get_int("media.cleanup_grace_sec", 3600)
        mngr = SystemMediaMngr(session)
        orphans = await mngr.orphans(grace_sec=grace or 0)
        if not orphans:
            return []
        to_delete = [(m.backend, all_storage_keys(m)) for m in orphans]
        for media in orphans:
            await mngr.delete(media)
        return to_delete

    async def exec_cron_media_sweep_stale(self, session: AsyncSession) -> int:
        jobs = WorkerJobsMngr(session)
        stale_sec = int(getattr(self.cfg, "MEDIA_JOB_STALE_AFTER_SEC", _DEFAULT_STALE_JOB_SEC) or _DEFAULT_STALE_JOB_SEC)
        return await jobs.sweep_stale(timedelta(seconds=stale_sec))


__all__ = ["BillingExecutor"]
