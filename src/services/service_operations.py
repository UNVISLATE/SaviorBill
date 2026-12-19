"""Фоновые операции над услугами: action/renew/upgrade/auto_renew."""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, TYPE_CHECKING

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from enums import (
    Delivery,
    OperationKind,
    OperationStatus,
    PayStatus,
    ServiceAction,
    UsvcStatus,
)
from lua.integrations.delivery import LuaService, PreparedLuaAction
from models.operations import OperationModel
from models.promo_codes import PromoCodesModel
from models.promo_reservation import PromoReservationsModel
from models.promo_use import PromoUseModel
from models.service import ServiceModel
from models.user import UserModel
from models.user_services import UserServicesMngr, UserServicesModel
from services.account import lock_account
from services.account_events import publish_order_updated
from services.audit import audit
from services.operation_flows import (
    OperationContext,
    _finish_status,
    _lock_operation,
    register_compensator,
    register_handler,
)
from services.operations import finish_operation, publish_operation_updated
from services.scheduler_outbox import (
    cancel_apply_config,
    cancel_auto_renew,
    cancel_service_expire,
    schedule_apply_config,
    schedule_auto_renew,
    schedule_delivery,
    schedule_provision_poll,
    schedule_service_expire,
)
from utils.datetime_utils import utc_now

if TYPE_CHECKING:
    from services.billing_executor import BillingExecutor

log = logging.getLogger("saviorbill.operations.services")


async def _event_outbox(session, event: str, ctx: dict, *, event_id: str) -> None:
    """Поставить триггер-событие в outbox (исполняется воркером без HTTP-ожидания)."""
    from services.trigger_events import enqueue_trigger_event

    await enqueue_trigger_event(session, event, ctx, event_id=event_id)


async def _prepare_lua_action(
    ex: "BillingExecutor",
    session: AsyncSession,
    usvc: UserServicesModel,
    service: ServiceModel,
    acc: UserModel,
    action: str,
    *,
    reconfigure_ctx: dict | None = None,
    current_payment_id: int | None = None,
    operation_id: int | None = None,
):
    usvc._reconfigure_ctx = reconfigure_ctx
    usvc._current_payment_id = current_payment_id
    usvc._operation_id = operation_id
    mngr = await ex._usvc_mngr(session)
    issuer = get_issuer_safe(session, service, mngr)
    if not isinstance(issuer, LuaService):
        return None, None
    plan = await issuer.prepare_action(usvc, service, acc, action)
    return plan, mngr.bus


def get_issuer_safe(session, service, mngr):
    from lifecycle.delivery import get_issuer

    return get_issuer(
        service.delivery, session, mngr.bus, mngr.box, dispatcher=mngr.dispatcher
    )


async def _call_plans(bus, plans: list[PreparedLuaAction]) -> list[dict]:
    results: list[dict] = []
    if bus is None:
        return results
    for plan in plans:
        try:
            res = await bus.call(
                "run_script", plan.payload, metric_label=plan.metric_label
            )
        except Exception as exc:
            raise RuntimeError(
                f"lua action '{plan.action}' failed: {type(exc).__name__}"
            ) from exc
        results.append(res)
    return results


def _apply_lua_result(
    usvc: UserServicesModel, plan: PreparedLuaAction, res: dict
) -> None:
    LuaService.apply_action(usvc, plan.action, res, plan.resolved_version)


def _lua_refs(results: list[dict] | None) -> dict:
    """Краткие ссылки на Lua-исполнения для result_payload операции.

    Полные логи не дублируются в БД операции: храним correlation id (и число
    строк логов для ориентира), сами логи доступны по cid/в task_archive.
    """
    cids: list[str] = []
    log_count = 0
    for res in results or []:
        if not isinstance(res, dict):
            continue
        cid = res.get("_lua_cid")
        if cid:
            cids.append(str(cid))
        logs = res.get("logs")
        if isinstance(logs, list):
            log_count += len(logs)
    if not cids:
        return {}
    out: dict = {"lua_cid": cids[-1]}
    if len(cids) > 1:
        out["lua_cids"] = cids
    if log_count:
        out["lua_log_count"] = log_count
    return out


async def _release_promo(
    session: AsyncSession, promo_id: int | None, usvc_id: int, *, audit_action: str
) -> None:
    if not promo_id:
        return
    promo = await session.scalar(
        select(PromoCodesModel)
        .where(PromoCodesModel.id == int(promo_id))
        .with_for_update()
    )
    if promo is None:
        return
    use = await session.scalar(
        select(PromoUseModel).where(
            PromoUseModel.promocode_id == promo.id,
            PromoUseModel.order_id == usvc_id,
        )
    )
    reservation = await session.scalar(
        select(PromoReservationsModel).where(
            PromoReservationsModel.promocode_id == promo.id,
            PromoReservationsModel.order_id == usvc_id,
        )
    )
    released = 0
    if use is not None:
        await session.delete(use)
        released += 1
    if reservation is not None:
        await session.delete(reservation)
        from services.scheduler_outbox import cancel_promo_reservation_expire

        await cancel_promo_reservation_expire(session, reservation.id)
        released += 1
    if released and (promo.used_count or 0) > 0:
        promo.used_count = max(0, promo.used_count - released)
    if released:
        await audit(
            session,
            action=audit_action,
            target_type="user_service",
            target_id=usvc_id,
            result="warn",
            meta={"promocode_id": promo_id, "order_id": usvc_id},
        )


async def _refund_balance_charge(
    session: AsyncSession, account_id: int, charged_bonus: Decimal, charged_balance: Decimal
) -> None:
    if charged_bonus <= 0 and charged_balance <= 0:
        return
    acc = await lock_account(session, account_id)
    if acc is None:
        return
    if charged_bonus > 0 and hasattr(acc, "bonus_balance"):
        acc.bonus_balance += charged_bonus
    if charged_balance > 0:
        acc.balance += charged_balance


async def _compensate_service_action(
    ex: "BillingExecutor",
    session: AsyncSession,
    op: OperationModel,
    code: str,
    message: str | None,
) -> str | None:
    await audit(
        session,
        action="service.action.failed",
        target_type="user_service",
        target_id=str(op.target_id),
        result="warn",
        meta={"kind": op.kind, "error_code": code, "error": (message or "")[:256]},
    )
    return None


async def _compensate_service_renew_upgrade(
    ex: "BillingExecutor",
    session: AsyncSession,
    op: OperationModel,
    code: str,
    message: str | None,
) -> str | None:
    req = dict(op.request_payload or {})
    source = str(req.get("source") or "balance")
    payment_id = req.get("payment_id")
    usvc_id = int(op.target_id or 0)
    audit_action = (
        "service.renew.failed"
        if op.kind == OperationKind.SERVICE_RENEW
        else "service.upgrade.failed"
    )
    override: str | None = None
    if source == "payment" and payment_id:
        from models.user_payments import UserPaymentsModel

        payment = await session.get(
            UserPaymentsModel,
            int(payment_id),
            populate_existing=True,
            with_for_update=True,
        )
        if payment is not None and payment.status == PayStatus.PAID:
            payment.status = PayStatus.REVIEW
            payment.private_data = {
                **(payment.private_data or {}),
                "review_reason": "fulfillment_error",
                "fulfillment_error": (message or code)[:512],
                "fulfill_operation_id": op.id,
            }
            await audit(
                session,
                action="payment.fulfillment_error",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={"target": str(payment.target), "error": (message or code)[:256]},
            )
            from models.admin_tasks import AdminTasksMngr

            await AdminTasksMngr(session, vk=ex.vk).open(
                task_type="payment_fulfillment_error",
                ref_type="payment",
                ref_id=payment.id,
                severity="critical",
                required_perm="purchases.refund",
                last_error=(message or code)[:512],
                payload={
                    "target": str(payment.target),
                    "user_svc_id": payment.user_svc_id,
                    "operation_id": op.id,
                },
            )
            override = OperationStatus.REVIEW
    else:
        charged_bonus = Decimal(str(req.get("charged_bonus") or "0"))
        charged_balance = Decimal(str(req.get("charged_balance") or "0"))
        if charged_bonus > 0 or charged_balance > 0:
            await _refund_balance_charge(
                session, op.account_id, charged_bonus, charged_balance
            )
        if op.kind == OperationKind.SERVICE_AUTO_RENEW:
            usvc = await session.get(
                UserServicesModel,
                usvc_id,
                populate_existing=True,
                with_for_update=True,
            )
            if usvc is not None:
                usvc.auto_renew_attempts = int(usvc.auto_renew_attempts or 0) + 1
                usvc.auto_renew_last_error = "operation_failed"
                if usvc.expires_at is not None and (
                    usvc.expires_at - utc_now()
                ).total_seconds() > 3720:
                    await schedule_auto_renew(
                        session, usvc.id, usvc.expires_at - timedelta(hours=1)
                    )
                acc = await session.get(UserModel, usvc.account_id)
                await _event_outbox(
                    session,
                    "service.auto_renew.failed",
                    {
                        "order": {
                            "id": usvc.id,
                            "service_id": usvc.service_id,
                        },
                        "reason": "operation_failed",
                        "price": str(req.get("price") or usvc.price),
                        "user": {
                            "id": getattr(acc, "id", usvc.account_id),
                            "login": getattr(acc, "login", None),
                        },
                    },
                    event_id=f"svc:{usvc.id}:autorenew:{op.id}:failed",
                )

    await _release_promo(
        session, req.get("promocode_id"), usvc_id, audit_action="promo.renew_upgrade_rollback"
    )
    await audit(
        session,
        action=audit_action,
        target_type="user_service",
        target_id=str(usvc_id),
        result="warn",
        meta={
            "error_code": code,
            "error": (message or "")[:256],
            "source": source,
            "payment_id": payment_id,
        },
    )
    return override


async def _handle_service_action(
    ex: "BillingExecutor",
    sm: async_sessionmaker[AsyncSession],
    op: OperationContext,
) -> None:
    usvc_id = int(op.target_id or 0)
    req = op.request_payload
    action = str(req.get("action") or "").strip().lower()
    if not action:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "action is required")

    plans: list[PreparedLuaAction] = []
    bus = None
    async with sm() as session:
        usvc = await session.get(UserServicesModel, usvc_id)
        if usvc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
        service = await session.get(ServiceModel, usvc.service_id)
        if service is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog service not found")
        acc = await session.get(UserModel, usvc.account_id)
        if acc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
        if service.delivery == Delivery.LUA:
            plan, bus = await _prepare_lua_action(
                ex, session, usvc, service, acc, action, operation_id=op.id
            )
            if plan is not None:
                plans = [plan]

    results = await _call_plans(bus, plans)

    async with sm() as session:
        op_row = await _lock_operation(session, op.id)
        if op_row is None or op_row.status in OperationStatus.TERMINAL:
            return
        usvc = await session.scalar(
            select(UserServicesModel)
            .where(UserServicesModel.id == usvc_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if usvc is None:
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                error_code="service_missing",
                error_message="service order not found",
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            return
        if usvc.status == UsvcStatus.PROVISIONING and action not in (
            ServiceAction.POLL,
            ServiceAction.DELETE,
            ServiceAction.STOP,
        ):
            raise HTTPException(
                status.HTTP_409_CONFLICT, "service is currently provisioning"
            )
        for plan, res in zip(plans, results):
            _apply_lua_result(usvc, plan, res)
        post_status = req.get("post_status")
        if post_status:
            usvc.status = str(post_status)
        if usvc.status == UsvcStatus.PROVISIONING:
            poll_cfg = (usvc.private_data or {}).get("_provisioning") or {}
            interval = int(poll_cfg.get("interval_sec") or 15)
            await schedule_provision_poll(
                session, usvc.id, utc_now() + timedelta(seconds=interval)
            )
        if action in (ServiceAction.FREEZE, ServiceAction.DELETE) or post_status in (
            UsvcStatus.CANCELLED,
            UsvcStatus.EXPIRED,
        ):
            await cancel_service_expire(session, usvc.id)
            await cancel_auto_renew(session, usvc.id)
            await cancel_apply_config(session, usvc.id)
        elif action == ServiceAction.UNFREEZE and usvc.expires_at is not None:
            await schedule_service_expire(session, usvc.id, usvc.expires_at)
        if (
            action != ServiceAction.DELETE
            and post_status not in (UsvcStatus.CANCELLED, UsvcStatus.EXPIRED)
            and usvc.status in (UsvcStatus.ACTIVE, UsvcStatus.STOPPED)
            and usvc.expires_at is not None
        ):
            await schedule_service_expire(session, usvc.id, usvc.expires_at)
        free_key = usvc.product_key
        audit_action = (
            "service.custom_action" if action.startswith("custom.") else "service.action"
        )
        await audit(
            session,
            action=audit_action,
            actor_id=op.actor_id or op.account_id,
            target_type="user_service",
            target_id=str(usvc.id),
            meta={
                "service_id": usvc.service_id,
                "action": action,
                "operation_id": op.id,
            },
        )
        result = {
            "order_id": usvc.id,
            "status": usvc.status,
            "action": action,
            "expires_at": usvc.expires_at.isoformat() if usvc.expires_at else None,
            **_lua_refs(results),
        }
        if free_key:
            result["product_key"] = free_key
        finish_operation(op_row, status=OperationStatus.SUCCEEDED, result_payload=result)
        if action.startswith("custom."):
            ctx = {
                "order": {"id": usvc.id, "service_id": usvc.service_id},
                "action_key": action,
                "user": {"id": op.account_id},
            }
            await _event_outbox(
                session, "service.custom_action", ctx, event_id=f"svc:{usvc.id}:op:{op.id}"
            )
        await session.commit()
        await publish_operation_updated(ex.vk, op_row)
        await publish_order_updated(
            ex.vk, usvc.account_id, usvc.id, usvc.service_id, usvc.status
        )
        return


async def _apply_renew_db(
    ex: "BillingExecutor",
    session: AsyncSession,
    usvc: UserServicesModel,
    service: ServiceModel,
    acc: UserModel,
    *,
    duration: int,
    target_config: dict | None,
    price: Decimal | None,
    renew_res: dict | None,
    renew_plan: PreparedLuaAction | None,
) -> None:
    now = utc_now()
    is_future = (
        usvc.status in (UsvcStatus.ACTIVE, UsvcStatus.STOPPED)
        and usvc.expires_at is not None
        and usvc.expires_at > now
    )
    old_expires = usvc.expires_at
    if target_config is not None and is_future:
        if getattr(usvc, "pending_order_config", None):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "another configuration change is already scheduled for the next period",
            )
    new_expires = (
        old_expires + timedelta(seconds=duration)
        if is_future and old_expires is not None
        else now + timedelta(seconds=duration)
    )
    if not is_future and usvc.status == UsvcStatus.EXPIRED:
        usvc.status = UsvcStatus.ACTIVE

    if renew_plan is not None and renew_res is not None:
        _apply_lua_result(usvc, renew_plan, renew_res)
        if renew_res.get("expires_at") is None:
            usvc.expires_at = new_expires
    else:
        usvc.expires_at = new_expires
    usvc.duration = duration
    if price is not None and price >= Decimal("0"):
        usvc.price = price

    if target_config is not None:
        if is_future and old_expires is not None:
            usvc.pending_order_config = target_config
            usvc.pending_apply_at = old_expires
            await schedule_apply_config(session, usvc.id, old_expires)
        else:
            usvc.order_config = target_config
            usvc.pending_order_config = None
            usvc.pending_apply_at = None

    if usvc.status in (UsvcStatus.ACTIVE, UsvcStatus.STOPPED) and usvc.expires_at is not None:
        await schedule_service_expire(session, usvc.id, usvc.expires_at)
        mngr = await ex._usvc_mngr(session)
        await mngr.schedule_auto_renew_if_enabled(usvc, service)


async def _handle_service_renew(
    ex: "BillingExecutor",
    sm: async_sessionmaker[AsyncSession],
    op: OperationContext,
) -> None:
    usvc_id = int(op.target_id or 0)
    req = dict(op.request_payload)
    duration = int(req.get("duration") or 0)
    if duration <= 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "duration is required")
    target_config = req.get("target_config")
    if not isinstance(target_config, dict):
        target_config = None
    price_raw = req.get("price")
    price = Decimal(str(price_raw)) if price_raw is not None else None
    payment_id = req.get("payment_id")

    renew_plan: PreparedLuaAction | None = None
    reconfig_plan: PreparedLuaAction | None = None
    plans: list[PreparedLuaAction] = []
    bus = None
    async with sm() as session:
        usvc = await session.get(UserServicesModel, usvc_id)
        if usvc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
        service = await session.get(ServiceModel, usvc.service_id)
        if service is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog service not found")
        acc = await session.get(UserModel, usvc.account_id)
        if acc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
        now = utc_now()
        is_future = (
            usvc.status in (UsvcStatus.ACTIVE, UsvcStatus.STOPPED)
            and usvc.expires_at is not None
            and usvc.expires_at > now
        )
        if service.delivery == Delivery.LUA:
            if target_config is not None and not is_future:
                old_cfg = dict(usvc.order_config or {})
                usvc.order_config = target_config
                usvc._reconfigure_ctx = {
                    "old_config": old_cfg,
                    "new_config": target_config,
                }
                reconfig_plan, bus = await _prepare_lua_action(
                    ex,
                    session,
                    usvc,
                    service,
                    acc,
                    ServiceAction.RECONFIGURE,
                    reconfigure_ctx={
                        "old_config": old_cfg,
                        "new_config": target_config,
                    },
                    current_payment_id=int(payment_id) if payment_id else None,
                    operation_id=op.id,
                )
                if reconfig_plan is not None:
                    plans.append(reconfig_plan)
            renew_plan, bus = await _prepare_lua_action(
                ex,
                session,
                usvc,
                service,
                acc,
                ServiceAction.RENEW,
                current_payment_id=int(payment_id) if payment_id else None,
                operation_id=op.id,
            )
            if renew_plan is not None:
                plans.append(renew_plan)

    results = await _call_plans(bus, plans)
    result_idx = 0
    reconfig_res = None
    renew_res = None
    if reconfig_plan is not None:
        reconfig_res = results[result_idx]
        result_idx += 1
    if renew_plan is not None:
        renew_res = results[result_idx]

    async with sm() as session:
        op_row = await _lock_operation(session, op.id)
        if op_row is None or op_row.status in OperationStatus.TERMINAL:
            return
        usvc = await session.scalar(
            select(UserServicesModel)
            .where(UserServicesModel.id == usvc_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if usvc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
        service = await session.get(ServiceModel, usvc.service_id)
        acc = await lock_account(session, usvc.account_id)
        if service is None or acc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account or service not found")
        if usvc.status not in (UsvcStatus.ACTIVE, UsvcStatus.STOPPED, UsvcStatus.EXPIRED):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"service cannot be renewed in status '{usvc.status}'",
            )
        if reconfig_plan is not None and reconfig_res is not None:
            _apply_lua_result(usvc, reconfig_plan, reconfig_res)
        await _apply_renew_db(
            ex,
            session,
            usvc,
            service,
            acc,
            duration=duration,
            target_config=target_config,
            price=price,
            renew_res=renew_res,
            renew_plan=renew_plan,
        )
        promo_id = req.get("promocode_id")
        if promo_id:
            from models.promo_codes import PromoCodesMngr

            promo = await session.get(PromoCodesModel, int(promo_id))
            if promo is not None:
                already = await session.scalar(
                    select(PromoUseModel.id).where(
                        PromoUseModel.promocode_id == promo.id,
                        PromoUseModel.order_id == usvc.id,
                    )
                )
                if already is None:
                    await PromoCodesMngr(session).record_use(promo, acc, usvc.id)
        is_auto = op.kind == OperationKind.SERVICE_AUTO_RENEW
        if is_auto:
            usvc.auto_renew_attempts = 0
            usvc.auto_renew_last_error = None
        effective_price = price if price is not None else usvc.price
        await audit(
            session,
            action=(
                "service.auto_renew.success" if is_auto else "service.renew"
            ),
            actor_id=op.actor_id or op.account_id,
            target_type="user_service",
            target_id=str(usvc.id),
            meta={
                "service_id": service.id,
                "price": str(effective_price),
                "duration": duration,
                "source": req.get("source"),
                "payment_id": payment_id,
                "operation_id": op.id,
            },
        )
        result = {
            "order_id": usvc.id,
            "status": usvc.status,
            "duration": duration,
            "price": str(usvc.price),
            "expires_at": usvc.expires_at.isoformat() if usvc.expires_at else None,
            **_lua_refs(results),
        }
        finish_operation(op_row, status=OperationStatus.SUCCEEDED, result_payload=result)
        if is_auto:
            await _event_outbox(
                session,
                "service.auto_renew.success",
                {
                    "order": {"id": usvc.id, "service_id": service.id},
                    "price": str(effective_price),
                    "user": {"id": acc.id, "login": getattr(acc, "login", None)},
                },
                event_id=f"svc:{usvc.id}:autorenew:{op.id}:success",
            )
        if target_config is not None and usvc.pending_apply_at is not None:
            await _event_outbox(
                session,
                "service.config.scheduled",
                {
                    "order": {"id": usvc.id, "service_id": service.id},
                    "apply_at": usvc.pending_apply_at.isoformat(),
                    "user": {"id": op.account_id},
                },
                event_id=f"cfg:{usvc.id}:op:{op.id}",
            )
        await session.commit()
        await publish_operation_updated(ex.vk, op_row)
        await publish_order_updated(
            ex.vk, usvc.account_id, usvc.id, usvc.service_id, usvc.status
        )


async def _handle_service_upgrade(
    ex: "BillingExecutor",
    sm: async_sessionmaker[AsyncSession],
    op: OperationContext,
) -> None:
    usvc_id = int(op.target_id or 0)
    req = dict(op.request_payload)
    new_cfg = req.get("new_config")
    if not isinstance(new_cfg, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "new_config is required")
    new_price = Decimal(str(req.get("new_price") or "0"))
    payment_id = req.get("payment_id")
    source = str(req.get("source") or "balance")

    plan: PreparedLuaAction | None = None
    bus = None
    async with sm() as session:
        usvc = await session.get(UserServicesModel, usvc_id)
        if usvc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
        service = await session.get(ServiceModel, usvc.service_id)
        if service is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog service not found")
        acc = await session.get(UserModel, usvc.account_id)
        if acc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
        if service.delivery == Delivery.LUA:
            old_cfg = dict(usvc.order_config or {})
            usvc.order_config = new_cfg
            usvc.price = new_price
            plan, bus = await _prepare_lua_action(
                ex,
                session,
                usvc,
                service,
                acc,
                ServiceAction.UPGRADE,
                reconfigure_ctx={"old_config": old_cfg, "new_config": new_cfg},
                current_payment_id=int(payment_id) if payment_id else None,
                operation_id=op.id,
            )

    results = await _call_plans(bus, [plan] if plan is not None else [])
    res = results[0] if results and plan is not None else None

    async with sm() as session:
        op_row = await _lock_operation(session, op.id)
        if op_row is None or op_row.status in OperationStatus.TERMINAL:
            return
        usvc = await session.scalar(
            select(UserServicesModel)
            .where(UserServicesModel.id == usvc_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if usvc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
        service = await session.get(ServiceModel, usvc.service_id)
        acc = await lock_account(session, usvc.account_id)
        if service is None or acc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account or service not found")
        if source != "refund" and usvc.status != UsvcStatus.ACTIVE:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"instant upgrade is only available for active services (current: '{usvc.status}')",
            )
        if plan is not None and res is not None:
            _apply_lua_result(usvc, plan, res)
        usvc.order_config = new_cfg
        usvc.price = new_price
        usvc.pending_order_config = None
        usvc.pending_apply_at = None
        if usvc.status == UsvcStatus.PROVISIONING:
            poll_cfg = (usvc.private_data or {}).get("_provisioning") or {}
            interval = int(poll_cfg.get("interval_sec") or 15)
            await schedule_provision_poll(
                session, usvc.id, utc_now() + timedelta(seconds=interval)
            )
        if usvc.status == UsvcStatus.ACTIVE and usvc.expires_at is not None:
            await schedule_service_expire(session, usvc.id, usvc.expires_at)
        promo_id = req.get("promocode_id")
        if promo_id and source != "refund":
            from models.promo_codes import PromoCodesMngr

            promo = await session.get(PromoCodesModel, int(promo_id))
            if promo is not None:
                already = await session.scalar(
                    select(PromoUseModel.id).where(
                        PromoUseModel.promocode_id == promo.id,
                        PromoUseModel.order_id == usvc.id,
                    )
                )
                if already is None:
                    await PromoCodesMngr(session).record_use(promo, acc, usvc.id)
        await audit(
            session,
            action=(
                "payment.refund_upgrade_reverted"
                if source == "refund"
                else "service.upgrade"
            ),
            actor_id=op.actor_id or op.account_id,
            target_type="user_service",
            target_id=str(usvc.id),
            meta={
                "service_id": service.id,
                "new_price": str(new_price),
                "source": source,
                "payment_id": payment_id,
                "operation_id": op.id,
            },
        )
        result = {
            "order_id": usvc.id,
            "status": usvc.status,
            "price": str(usvc.price),
            "operation_id": op.id,
            **_lua_refs([res] if res is not None else []),
        }
        finish_operation(op_row, status=OperationStatus.SUCCEEDED, result_payload=result)
        await session.commit()
        await publish_operation_updated(ex.vk, op_row)
        await publish_order_updated(
            ex.vk, usvc.account_id, usvc.id, usvc.service_id, usvc.status
        )


async def _handle_service_retry(
    ex: "BillingExecutor",
    sm: async_sessionmaker[AsyncSession],
    op: OperationContext,
) -> None:
    usvc_id = int(op.target_id or 0)
    async with sm() as session:
        op_row = await _lock_operation(session, op.id)
        if op_row is None or op_row.status in OperationStatus.TERMINAL:
            return
        usvc = await session.scalar(
            select(UserServicesModel)
            .where(UserServicesModel.id == usvc_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if usvc is None:
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                error_code="service_missing",
                error_message="service order not found",
                result_payload=None,
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            return
        if usvc.status == UsvcStatus.PROVISIONING:
            poll_cfg = (usvc.private_data or {}).get("_provisioning") or {}
            interval = int(poll_cfg.get("interval_sec") or 15)
            await schedule_provision_poll(
                session, usvc.id, utc_now() + timedelta(seconds=min(interval, 5))
            )
            mode = "provision_poll"
        elif usvc.status == UsvcStatus.FAILED:
            usvc.delivery_attempts = 0
            usvc.error = None
            await schedule_delivery(
                session,
                usvc.id,
                utc_now(),
                payload={"via": "admin_retry", "operation_id": op.id, "force": True},
                rearm=True,
            )
            mode = "delivery"
        else:
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                error_code="retry_not_allowed",
                error_message="retry is only possible for failed or provisioning services",
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            return
        result = {
            "order_id": usvc.id,
            "queued": True,
            "mode": mode,
            "status": usvc.status,
        }
        finish_operation(op_row, status=OperationStatus.SUCCEEDED, result_payload=result)
        await session.commit()
        await publish_operation_updated(ex.vk, op_row)


register_handler(OperationKind.SERVICE_ACTION, _handle_service_action)
register_handler(OperationKind.SERVICE_RENEW, _handle_service_renew)
register_handler(OperationKind.SERVICE_UPGRADE, _handle_service_upgrade)
register_handler(OperationKind.SERVICE_AUTO_RENEW, _handle_service_renew)
register_handler(OperationKind.SERVICE_RETRY, _handle_service_retry)

register_compensator(OperationKind.SERVICE_ACTION, _compensate_service_action)
register_compensator(OperationKind.SERVICE_UPGRADE, _compensate_service_renew_upgrade)
register_compensator(OperationKind.SERVICE_RENEW, _compensate_service_renew_upgrade)
register_compensator(OperationKind.SERVICE_AUTO_RENEW, _compensate_service_renew_upgrade)
register_compensator(OperationKind.SERVICE_RETRY, _compensate_service_action)


__all__ = [
    "_compensate_service_action",
    "_compensate_service_renew_upgrade",
    "_event_outbox",
    "_prepare_lua_action",
]
