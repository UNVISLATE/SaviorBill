"""Исполнение фоновых операций: claim → prepare → Lua/внешний вызов → apply."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, Awaitable, Callable, TYPE_CHECKING

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dependencies.payment import PayMngr
from enums import (
    OperationKind,
    OperationStatus,
    PayAction,
    PayStatus,
    PayTarget,
    ScriptKind,
    UsvcStatus,
)
from lua.context import LuaRunner, build_payment_ctx
from models.operations import OperationModel
from models.user import UserModel
from models.user_payments import UserPaymentsModel
from models.user_services import UserServicesModel
from services.account_events import publish_account_event
from services.audit import audit
from services.operations import (
    finish_operation,
    mark_operation_processing,
    publish_operation_updated,
)
from services.scheduler_outbox import schedule_payment_recheck
from utils.datetime_utils import utc_now

if TYPE_CHECKING:
    from services.billing_executor import BillingExecutor

log = logging.getLogger("saviorbill.operations")


def _lua_ref(res: dict | None) -> dict:
    """Ссылка на Lua-исполнение для result_payload операции (без дублирования логов)."""
    if not isinstance(res, dict):
        return {}
    cid = res.get("_lua_cid")
    if not cid:
        return {}
    out: dict = {"lua_cid": str(cid)}
    logs = res.get("logs")
    if isinstance(logs, list) and logs:
        out["lua_log_count"] = len(logs)
    return out


@dataclass(slots=True)
class OperationContext:
    id: int
    account_id: int
    actor_id: int | None
    kind: str
    target_type: str
    target_id: int | None
    request_payload: dict[str, Any]

    @classmethod
    def from_model(cls, op: OperationModel) -> "OperationContext":
        return cls(
            id=int(op.id),
            account_id=int(op.account_id),
            actor_id=int(op.actor_id) if op.actor_id is not None else None,
            kind=str(op.kind),
            target_type=str(op.target_type),
            target_id=int(op.target_id) if op.target_id is not None else None,
            request_payload=dict(op.request_payload or {}),
        )


OperationHandler = Callable[
    ["BillingExecutor", async_sessionmaker[AsyncSession], OperationContext],
    Awaitable[None],
]


async def _lock_operation(
    session: AsyncSession, operation_id: int
) -> OperationModel | None:
    return await session.scalar(
        select(OperationModel)
        .where(OperationModel.id == operation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def _claim_operation(
    sm: async_sessionmaker[AsyncSession], operation_id: int
) -> OperationContext | None:
    async with sm() as session:
        op = await _lock_operation(session, operation_id)
        if op is None or op.status in OperationStatus.TERMINAL:
            return None
        if op.status == OperationStatus.PENDING:
            mark_operation_processing(op)
        else:
            op.updated_at = utc_now()
        context = OperationContext.from_model(op)
        await session.commit()
        return context


async def _record_retry_error(
    sm: async_sessionmaker[AsyncSession], operation_id: int, exc: Exception
) -> None:
    text = f"{type(exc).__name__}: {exc}"[:2000]
    try:
        async with sm() as session:
            op = await _lock_operation(session, operation_id)
            if op is None or op.status in OperationStatus.TERMINAL:
                return
            op.error_code = "retry_error"
            op.error_message = text
            op.updated_at = utc_now()
            await session.commit()
    except Exception:  # noqa: BLE001 - не скрываем исходную ошибку операции
        log.exception("failed to record operation retry error op=%s", operation_id)


async def _finish_status(
    ex: "BillingExecutor",
    sm: async_sessionmaker[AsyncSession],
    operation_id: int,
    *,
    status_value: str,
    result: dict[str, Any] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    compensate: bool = True,
) -> OperationModel | None:
    async with sm() as session:
        op = await _lock_operation(session, operation_id)
        if op is None or op.status in OperationStatus.TERMINAL:
            return None
        effective_status = status_value
        if compensate and status_value in (
            OperationStatus.FAILED,
            OperationStatus.REVIEW,
        ):
            override = await _compensate_operation(
                ex, session, op, error_code or "operation_failed", error_message
            )
            if override:
                effective_status = override
        finish_operation(
            op,
            status=effective_status,
            result_payload=result,
            error_code=error_code,
            error_message=error_message[:2000] if error_message else None,
        )
        await session.flush()
        await session.commit()
    await publish_operation_updated(ex.vk, op)
    return op


async def fail_operation_in_session(
    ex: "BillingExecutor",
    session: AsyncSession,
    operation_id: int,
    error_message: str,
) -> OperationModel | None:
    """Пометить операцию failed после исчерпания попыток task (в транзакции consumer)."""
    op = await _lock_operation(session, operation_id)
    if op is None or op.status in OperationStatus.TERMINAL:
        return None
    override = await _compensate_operation(
        ex, session, op, "task_dead", error_message
    )
    finish_operation(
        op,
        status=override or OperationStatus.FAILED,
        result_payload=op.result_payload,
        error_code="task_dead",
        error_message=error_message[:2000],
    )
    await session.flush()
    return op


async def run_operation(
    ex: "BillingExecutor",
    sm: async_sessionmaker[AsyncSession],
    operation_id: int,
) -> None:
    op = await _claim_operation(sm, operation_id)
    if op is None:
        return
    handler = _HANDLERS.get(op.kind)
    if handler is None:
        await _finish_status(
            ex,
            sm,
            op.id,
            status_value=OperationStatus.FAILED,
            error_code="unknown_kind",
            error_message=f"unknown operation kind: {op.kind}",
            compensate=False,
        )
        return
    try:
        await handler(ex, sm, op)
    except HTTPException as exc:
        await _finish_status(
            ex,
            sm,
            op.id,
            status_value=OperationStatus.FAILED,
            error_code=f"http_{exc.status_code}",
            error_message=str(exc.detail),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - retry через consumer/DLQ
        log.exception("operation %s (%s) failed, will retry", op.id, op.kind)
        await _record_retry_error(sm, op.id, exc)
        raise


# ---------------------------------------------------------------------------
# Compensation (ровно один раз в транзакции под lock операции)
# ---------------------------------------------------------------------------


async def _compensate_operation(
    ex: "BillingExecutor",
    session: AsyncSession,
    op: OperationModel,
    code: str,
    message: str | None,
) -> str | None:
    if op.status in OperationStatus.TERMINAL:
        return None
    handler = _COMPENSATORS.get(op.kind)
    if handler is None:
        return None
    return await handler(ex, session, op, code, message)


async def _compensate_payment_create(
    ex: "BillingExecutor",
    session: AsyncSession,
    op: OperationModel,
    code: str,
    message: str | None,
) -> str | None:
    payment = await session.get(
        UserPaymentsModel,
        op.target_id,
        populate_existing=True,
        with_for_update=True,
    )
    if payment is None:
        return None
    priv = dict(payment.private_data or {})
    if priv.get("create_failed_compensated"):
        if payment.status not in (PayStatus.FAILED, PayStatus.CANCELLED):
            payment.status = PayStatus.FAILED
        return None
    if payment.status == PayStatus.PENDING:
        payment.status = PayStatus.FAILED
    priv["error"] = (message or code)[:512]
    priv["create_failed_compensated"] = True
    payment.private_data = priv
    mngr = await ex._pay_mngr(session)
    if payment.target == PayTarget.SERVICE:
        await mngr._release_promo_reservation(payment)
        await mngr._cancel_unpaid_order(payment)
    await audit(
        session,
        action="payment.create_failed",
        target_type="payment",
        target_id=payment.id,
        result="warn",
        meta={"error_code": code, "error": (message or "")[:256]},
    )
    return None


async def _publish_payment_updated(
    ex: "BillingExecutor",
    payment: UserPaymentsModel,
    *,
    operation_id: int | None = None,
) -> None:
    if ex.vk is None or payment.account_id is None:
        return
    if operation_id is None:
        operation_id = (payment.private_data or {}).get("fulfill_operation_id")
    await publish_account_event(
        ex.vk,
        int(payment.account_id),
        "payment.updated",
        {
            "payment_id": int(payment.id),
            "status": str(payment.status),
            "target": str(payment.target),
            "user_svc_id": payment.user_svc_id,
            "payment_url": payment.payment_url,
            "operation_id": operation_id,
        },
    )


def _build_payment_payload(
    script,
    prov,
    payment: UserPaymentsModel,
    acc,
    secrets: dict,
    action: str,
    *,
    filename: str,
    version: int,
    sha256: str | None,
    request=None,
    return_url: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    ctx = LuaRunner._build_ctx_safely(
        ScriptKind.PAYMENT,
        build_payment_ctx,
        action,
        acc,
        payment,
        prov,
        secrets,
        request,
        return_url,
        script,
    )
    payload: dict[str, Any] = {
        "script": filename,
        "kind": ScriptKind.PAYMENT,
        "ctx": ctx,
        "script_version": version,
    }
    if prov.script_version is not None:
        payload["requested_version"] = prov.script_version
    if getattr(script, "id", None) is not None:
        payload["script_id"] = script.id
    if sha256:
        payload["script_sha256"] = sha256
    slug = getattr(script, "slug", None)
    return payload, (f"run_script:{slug}" if slug else None)


# ---------------------------------------------------------------------------
# payment.create
# ---------------------------------------------------------------------------


async def _handle_payment_create(
    ex: "BillingExecutor",
    sm: async_sessionmaker[AsyncSession],
    op: OperationContext,
) -> None:
    payment_id = int(op.target_id or 0)
    return_url = op.request_payload.get("return_url")
    async with sm() as session:
        mngr = await ex._pay_mngr(session)
        payment = await session.get(UserPaymentsModel, payment_id)
        if payment is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "payment not found")
        if payment.status != PayStatus.PENDING:
            await _finish_status(
                ex,
                sm,
                op.id,
                status_value=OperationStatus.SUCCEEDED,
                result={"payment_id": payment_id, "status": payment.status, "skipped": True},
                compensate=False,
            )
            return
        acc = await session.get(UserModel, payment.account_id)
        if acc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
        prov = await mngr._provider(payment.provider)
        script, filename, version, sha256 = await mngr._script(
            prov, PayAction.CREATE
        )
        payload, metric = _build_payment_payload(
            script,
            prov,
            payment,
            acc,
            mngr._secrets(prov),
            PayAction.CREATE,
            filename=filename,
            version=version,
            sha256=sha256,
            return_url=return_url,
        )
        bus = await ex._bus(session)

    res = await bus.call("run_script", payload, metric_label=metric)

    async with sm() as session:
        op_row = await _lock_operation(session, op.id)
        if op_row is None or op_row.status in OperationStatus.TERMINAL:
            return
        payment = await session.scalar(
            select(UserPaymentsModel)
            .where(UserPaymentsModel.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if payment is None:
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                error_code="payment_missing",
                error_message="payment not found",
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            return
        if payment.status != PayStatus.PENDING:
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                result_payload={"payment_id": payment.id, "status": payment.status},
                error_code="payment_not_pending",
                error_message=f"payment status changed to {payment.status}",
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            await _publish_payment_updated(ex, payment, operation_id=op.id)
            return

        pub = dict(res.get("public") or {})
        priv = dict(res.get("private") or {})
        pay_url = pub.get("pay_url") or pub.get("payment_url") or pub.get("url")
        if pay_url and "pay_url" not in pub:
            pub["pay_url"] = str(pay_url)
        payment.public_data = {**(payment.public_data or {}), **pub}
        payment.private_data = {**(payment.private_data or {}), **priv}
        payment.external_id = priv.get("external_id")
        payment.lua_script_version = version

        if not payment.payment_url:
            payment.status = PayStatus.FAILED
            payment.private_data = {
                **(payment.private_data or {}),
                "error": "provider returned no payment URL",
            }
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                error_code="no_payment_url",
                error_message="provider returned no payment URL",
            )
            await _compensate_payment_create(
                ex,
                session,
                op_row,
                "no_payment_url",
                "provider returned no payment URL",
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            await _publish_payment_updated(ex, payment, operation_id=op.id)
            return

        settings = ex._settings_mngr(session)
        after = await settings.get_int(
            "billing.pay_recheck.after_sec", ex.cfg.BILLING_PAY_RECHECK_AFTER
        )
        await schedule_payment_recheck(
            session,
            payment.id,
            utc_now() + timedelta(seconds=int(after or ex.cfg.BILLING_PAY_RECHECK_AFTER)),
        )
        finish_operation(
            op_row,
            status=OperationStatus.SUCCEEDED,
            result_payload={
                "payment_id": payment.id,
                "status": payment.status,
                "payment_url": payment.payment_url,
                **_lua_ref(res),
            },
        )
        await session.commit()
        await publish_operation_updated(ex.vk, op_row)
        await _publish_payment_updated(ex, payment, operation_id=op.id)


# ---------------------------------------------------------------------------
# payment.recheck
# ---------------------------------------------------------------------------


async def _prepare_recheck(
    ex: "BillingExecutor",
    session: AsyncSession,
    payment_id: int,
) -> tuple[UserPaymentsModel, dict, str | None, Any]:
    mngr = await ex._pay_mngr(session)
    payment = await session.get(UserPaymentsModel, payment_id)
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "payment not found")
    prov = await mngr._provider(payment.provider, enabled=False)
    script, filename, version, sha256 = await mngr._script(prov, PayAction.CHECK)
    acc = await session.get(UserModel, payment.account_id)
    payload, metric = _build_payment_payload(
        script,
        prov,
        payment,
        acc,
        mngr._secrets(prov),
        PayAction.CHECK,
        filename=filename,
        version=version,
        sha256=sha256,
    )
    bus = await ex._bus(session)
    return payment, payload, metric, (bus, version)


async def _apply_recheck_result(
    ex: "BillingExecutor",
    session: AsyncSession,
    payment: UserPaymentsModel,
    priv: dict,
    res: dict,
    version: int,
    *,
    mngr: PayMngr,
) -> str:
    if res.get("public"):
        payment.public_data = {**(payment.public_data or {}), **res["public"]}
    payment.private_data = {**(payment.private_data or {}), **priv}
    payment.lua_script_version = version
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
    payment.private_data = {**(payment.private_data or {}), **priv}

    if priv.get("ok") and priv.get("paid"):
        await mngr._settle(payment, priv, commit=False)
    elif priv.get("ok") and priv.get("failed"):
        payment.status = PayStatus.FAILED
        await mngr._release_promo_reservation(payment)
        await mngr._fire_payment_trigger(payment, "payment.failed")
    elif priv.get("ok") and priv.get("cancelled"):
        payment.status = PayStatus.CANCELLED
        await mngr._release_promo_reservation(payment)
        await mngr._fire_payment_trigger(payment, "payment.cancelled")
    return str(priv.get("check_result"))


async def _handle_payment_recheck(
    ex: "BillingExecutor",
    sm: async_sessionmaker[AsyncSession],
    op: OperationContext,
) -> None:
    payment_id = int(op.target_id or 0)
    async with sm() as session:
        payment = await session.get(UserPaymentsModel, payment_id)
        if payment is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "payment not found")
        if payment.status != PayStatus.PENDING:
            await _finish_status(
                ex,
                sm,
                op.id,
                status_value=OperationStatus.SUCCEEDED,
                result={"payment_id": payment_id, "status": payment.status, "skipped": True},
                compensate=False,
            )
            return
        _payment, payload, metric, extra = await _prepare_recheck(
            ex, session, payment_id
        )
        bus, version = extra

    res = await bus.call("run_script", payload, metric_label=metric)
    priv = dict(res.get("private") or {})

    async with sm() as session:
        op_row = await _lock_operation(session, op.id)
        if op_row is None or op_row.status in OperationStatus.TERMINAL:
            return
        payment = await session.scalar(
            select(UserPaymentsModel)
            .where(UserPaymentsModel.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if payment is None:
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                error_code="payment_missing",
                error_message="payment not found",
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            return
        if payment.status != PayStatus.PENDING:
            finish_operation(
                op_row,
                status=OperationStatus.SUCCEEDED,
                result_payload={
                    "payment_id": payment.id,
                    "status": payment.status,
                    "skipped": True,
                },
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            return
        mngr = await ex._pay_mngr(session)
        check_result = await _apply_recheck_result(
            ex, session, payment, priv, res, version, mngr=mngr
        )
        if priv.get("ok") is False:
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                result_payload={
                    "payment_id": payment.id,
                    "status": payment.status,
                    "check_result": check_result,
                    **_lua_ref(res),
                },
                error_code="check_failed",
                error_message=str(priv.get("error") or "provider check failed")[:512],
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            await _publish_payment_updated(ex, payment, operation_id=op.id)
            return
        finish_operation(
            op_row,
            status=OperationStatus.SUCCEEDED,
            result_payload={
                "payment_id": payment.id,
                "status": payment.status,
                "check_result": check_result,
                **_lua_ref(res),
            },
        )
        await session.commit()
        await publish_operation_updated(ex.vk, op_row)
        await _publish_payment_updated(ex, payment, operation_id=op.id)


# ---------------------------------------------------------------------------
# payment.refund
# ---------------------------------------------------------------------------


async def _prepare_refund(
    ex: "BillingExecutor",
    session: AsyncSession,
    payment_id: int,
) -> tuple[dict, str | None, int, Any]:
    mngr = await ex._pay_mngr(session)
    payment = await session.get(UserPaymentsModel, payment_id)
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "payment not found")
    if payment.status != PayStatus.REFUNDING:
        return {}, None, 0, (None, payment.status)
    prov = await mngr._provider(payment.provider, enabled=False)
    script, filename, version, sha256 = await mngr._script(prov, PayAction.REFUND)
    acc = await session.get(UserModel, payment.account_id)
    payload, metric = _build_payment_payload(
        script,
        prov,
        payment,
        acc,
        mngr._secrets(prov),
        PayAction.REFUND,
        filename=filename,
        version=version,
        sha256=sha256,
    )
    bus = await ex._bus(session)
    return payload, metric, version, (bus, payment.status)


async def _compensate_payment_refund(
    ex: "BillingExecutor",
    session: AsyncSession,
    op: OperationModel,
    code: str,
    message: str | None,
) -> str | None:
    payment = await session.get(
        UserPaymentsModel,
        op.target_id,
        populate_existing=True,
        with_for_update=True,
    )
    if payment is None or payment.status != PayStatus.REFUNDING:
        return None
    await audit(
        session,
        action="payment.refund_unconfirmed",
        target_type="payment",
        target_id=payment.id,
        result="warn",
        meta={"provider": payment.provider, "error_code": code},
    )
    from models.admin_tasks import AdminTasksMngr

    await AdminTasksMngr(
        session, vk=(ex.vk)
    ).open(
        task_type="payment_refunding",
        ref_type="payment",
        ref_id=payment.id,
        severity="critical",
        required_perm="purchases.refund",
        payload={"provider": payment.provider, "error": (message or "")[:256]},
        last_error=(message or code or "refund_unconfirmed")[:512],
    )
    return OperationStatus.REVIEW


async def _handle_payment_refund(
    ex: "BillingExecutor",
    sm: async_sessionmaker[AsyncSession],
    op: OperationContext,
) -> None:
    payment_id = int(op.target_id or 0)
    async with sm() as session:
        payload, metric, version, extra = await _prepare_refund(ex, session, payment_id)
        bus, status_now = extra
        if not payload:
            await _finish_status(
                ex,
                sm,
                op.id,
                status_value=(
                    OperationStatus.SUCCEEDED
                    if status_now == PayStatus.REFUNDED
                    else OperationStatus.FAILED
                ),
                result={"payment_id": payment_id, "status": status_now},
                error_code=(
                    None if status_now == PayStatus.REFUNDED else "not_refunding"
                ),
                error_message=(
                    None if status_now == PayStatus.REFUNDED else "payment is not refunding"
                ),
                compensate=False,
            )
            return

    try:
        res = await bus.call("run_script", payload, metric_label=metric)
    except Exception as exc:
        # Провайдер мог выполнить возврат — не откатываем в PAID, оставляем
        # REFUNDING до ручной сверки/callback (и повторяем операцию).
        raise RuntimeError(f"refund provider call failed: {type(exc).__name__}") from exc

    priv = dict(res.get("private") or {})
    async with sm() as session:
        op_row = await _lock_operation(session, op.id)
        if op_row is None or op_row.status in OperationStatus.TERMINAL:
            return
        payment = await session.scalar(
            select(UserPaymentsModel)
            .where(UserPaymentsModel.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if payment is None:
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                error_code="payment_missing",
                error_message="payment not found",
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            return
        if res.get("public"):
            payment.public_data = {**(payment.public_data or {}), **res["public"]}
        payment.private_data = {**(payment.private_data or {}), **priv}
        payment.lua_script_version = version

        if payment.status != PayStatus.REFUNDING:
            finish_operation(
                op_row,
                status=OperationStatus.SUCCEEDED,
                result_payload={
                    "payment_id": payment.id,
                    "status": payment.status,
                    "skipped": True,
                },
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            return

        mngr = await ex._pay_mngr(session)
        if priv.get("ok") and priv.get("refunded"):
            await mngr._apply_refund(payment, priv)
            from models.admin_tasks import AdminTasksMngr

            await AdminTasksMngr(session, vk=ex.vk).mark_handled(
                ref_type="payment",
                ref_id=payment.id,
                action="refund",
                actor_id=op.actor_id,
            )
            finish_operation(
                op_row,
                status=OperationStatus.SUCCEEDED,
                result_payload={
                    "payment_id": payment.id,
                    "status": payment.status,
                    "refunded": True,
                    **_lua_ref(res),
                },
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            await _publish_payment_updated(ex, payment, operation_id=op.id)
            return
        if priv.get("ok") is False or (
            priv.get("failed") and not priv.get("refunded")
        ):
            payment.status = PayStatus.PAID
            await audit(
                session,
                action="payment.refund_rejected",
                target_type="payment",
                target_id=payment.id,
                result="warn",
                meta={
                    "provider": payment.provider,
                    "reason": priv.get("error", "provider rejected refund"),
                },
            )
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                result_payload={
                    "payment_id": payment.id,
                    "status": payment.status,
                    **_lua_ref(res),
                },
                error_code="refund_rejected",
                error_message=str(priv.get("error") or "provider rejected refund")[:512],
                compensate=False,
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            await _publish_payment_updated(ex, payment, operation_id=op.id)
            return

        # Провайдер принял запрос возврата, но подтверждение ещё не пришло.
        finish_operation(
            op_row,
            status=OperationStatus.SUCCEEDED,
            result_payload={
                "payment_id": payment.id,
                "status": payment.status,
                "refunded": False,
                **_lua_ref(res),
            },
        )
        await session.commit()
        await publish_operation_updated(ex.vk, op_row)
        await _publish_payment_updated(ex, payment, operation_id=op.id)


# ---------------------------------------------------------------------------
# payment.refund_to_balance
# ---------------------------------------------------------------------------


async def _handle_refund_to_balance(
    ex: "BillingExecutor",
    sm: async_sessionmaker[AsyncSession],
    op: OperationContext,
) -> None:
    payment_id = int(op.target_id or 0)
    actor_id = op.actor_id or 0
    async with sm() as session:
        op_row = await _lock_operation(session, op.id)
        if op_row is None or op_row.status in OperationStatus.TERMINAL:
            return
        mngr = await ex._pay_mngr(session)
        try:
            payment = await mngr.refund_to_balance(
                payment_id, actor_id=actor_id, commit=False
            )
        except HTTPException as exc:
            finish_operation(
                op_row,
                status=OperationStatus.FAILED,
                error_code=f"http_{exc.status_code}",
                error_message=str(exc.detail),
                compensate=False,
            )
            await session.commit()
            await publish_operation_updated(ex.vk, op_row)
            return
        from models.admin_tasks import AdminTasksMngr

        await AdminTasksMngr(session, vk=ex.vk).mark_handled(
            ref_type="payment",
            ref_id=payment.id,
            action="refund_to_balance",
            actor_id=op.actor_id,
        )
        finish_operation(
            op_row,
            status=OperationStatus.SUCCEEDED,
            result_payload={
                "payment_id": payment.id,
                "status": payment.status,
                "refunded_to_balance": True,
            },
        )
        await session.commit()
        await publish_operation_updated(ex.vk, op_row)
        await _publish_payment_updated(ex, payment, operation_id=op.id)


_HANDLERS: dict[str, OperationHandler] = {
    OperationKind.PAYMENT_CREATE: _handle_payment_create,
    OperationKind.PAYMENT_RECHECK: _handle_payment_recheck,
    OperationKind.PAYMENT_REFUND: _handle_payment_refund,
    OperationKind.PAYMENT_REFUND_TO_BALANCE: _handle_refund_to_balance,
}

_COMPENSATORS: dict[str, Callable[..., Awaitable[str | None]]] = {
    OperationKind.PAYMENT_CREATE: _compensate_payment_create,
    OperationKind.PAYMENT_REFUND: _compensate_payment_refund,
}

# Service/trigger handlers регистрируются в module scope после определения;
# экспортируем helper для расширения (service_operations).
def register_handler(kind: str, handler: OperationHandler) -> None:
    _HANDLERS[kind] = handler


def register_compensator(kind: str, handler: Callable[..., Awaitable[str | None]]) -> None:
    _COMPENSATORS[kind] = handler


__all__ = [
    "OperationContext",
    "run_operation",
    "fail_operation_in_session",
    "register_handler",
    "register_compensator",
]
