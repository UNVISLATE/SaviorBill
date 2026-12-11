"""Колбэк платёжной системы (вебхук/возврат) — обработка через скрипт провайдера."""

from __future__ import annotations

import valkey.asyncio as valkey
from fastapi import APIRouter, Depends, HTTPException, Request

from dependencies.payment import PayMngr, get_pay_mngr
from dependencies.ratelimit import LimitKind, rate_limit
from dependencies.triggers import get_dispatcher
from dependencies.valkey import get_valkey_client
from enums import PayStatus, PayTarget
from lifecycle.triggers import TriggerDispatcher, TriggerEvent
from models.user import UserModel
from models.user_services import UserServicesModel
from lua.schemas import LuaRequest
from schemas.payments import Payment
from services.audit import audit
from utils.idempotency import once
from utils.degrade import VALKEY_ERRORS, note_degraded

router = APIRouter(prefix="/api/v1/callback/payment", tags=["callback"])


async def _build_request(request: Request) -> LuaRequest:
    """Собрать :class:`LuaRequest` из вебхука: метод, ip, заголовки, query, тело.

    Тело парсится как JSON, иначе как форма. Скрипт провайдера сам проверяет
    подпись по заголовкам/телу.
    """
    body: dict = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:  # noqa: BLE001 — не JSON, пробуем форму
        try:
            form = await request.form()
            body = {k: v for k, v in form.items()}
        except Exception:  # noqa: BLE001 — пустое/нечитаемое тело
            body = {}
    return LuaRequest.build(
        method=request.method,
        ip=request.client.host if request.client else None,
        headers={k.lower(): v for k, v in request.headers.items()},
        query=dict(request.query_params),
        body=body,
    )


async def _notify(svc: PayMngr, triggers: TriggerDispatcher, payment) -> None:
    """Best-effort триггеры по итогам колбэка (оплата/выдача услуги/отмена/сбой)."""
    acc = await svc.s.get(UserModel, payment.account_id)
    email = acc.email if acc else None
    base = {
        "event_id": f"payment:{payment.id}:{payment.status}",
        "user": {
            "id": getattr(acc, "id", None),
            "login": getattr(acc, "login", None),
            "email": email,
        },
        "payment": {
            "id": payment.id,
            "amount": str(payment.amount),
            "currency": payment.currency,
            "target": payment.target,
            "status": payment.status,
        },
    }

    if payment.status == PayStatus.PAID:
        await triggers.fire(TriggerEvent.PAYMENT_PAID, base)
        if payment.target == PayTarget.SERVICE and payment.user_svc_id:
            usvc = await svc.s.get(UserServicesModel, payment.user_svc_id)
            if usvc is not None:
                ctx = {
                    **base,
                    "service": {
                        "id": usvc.service_id,
                        "status": usvc.status,
                        "public_data": usvc.public_data or {},
                    },
                }
                await triggers.fire(TriggerEvent.SERVICE_DELIVERED, ctx)
    elif payment.status == PayStatus.FAILED:
        await triggers.fire(TriggerEvent.PAYMENT_FAILED, base)
    elif payment.status in (PayStatus.CANCELLED, "cancelled"):
        await triggers.fire(TriggerEvent.PAYMENT_CANCELLED, base)


@router.api_route(
    "/{provider}",
    methods=["GET", "POST"],
    response_model=Payment,
    summary="Payment callback",
    description="Provider webhook endpoint. Accepts POST body or GET query parameters, passes the request to the provider callback script and handles it idempotently.",
    # Лимит по IP (не по бизнес-ключу/аккаунту — вебхук шлёт сам провайдер,
    # а не пользователь), чтобы не блокировать легитимные ретраи провайдера
    # при спокойном фоне и всё же остановить перебор/спам с одного адреса.
    dependencies=[Depends(rate_limit("payment.callback", LimitKind.CRITICAL))],
)
async def payment_callback(
    provider: str,
    request: Request,
    svc: PayMngr = Depends(get_pay_mngr),
    triggers: TriggerDispatcher = Depends(get_dispatcher),
    vk: valkey.Valkey = Depends(get_valkey_client),
) -> Payment:
    data = await _build_request(request)
    payment = await svc.callback(provider, data)

    # Валкей-дедупликация: повторный вебхук с тем же external_id и тем же
    # статусом — no-op, но смена статуса (напр. PAID -> REFUNDED) должна
    # проходить в аудит и триггеры.
    dedup_key = f"pay:callback:{provider}:{payment.external_id or payment.id}:{payment.status}"
    try:
        first_time = await once(vk, dedup_key)
    except VALKEY_ERRORS as exc:
        # callback() has only flushed the transaction; returning 503 lets the
        # request lifecycle roll it back before the provider retries.
        note_degraded("payment_callback", exc)
        raise HTTPException(
            status_code=503,
            detail="payment service temporarily unavailable",
            headers={"Retry-After": "5"},
        ) from None

    if first_time:
        ip = request.client.host if request.client else None
        result = "ok" if payment.status == PayStatus.PAID else "pending"
        if payment.status == PayStatus.FAILED:
            result = "failed"
        await audit(
            svc.s,
            action="payment.callback",
            actor_id=payment.account_id or None,
            target_type="payment",
            target_id=str(payment.id),
            ip=ip,
            result=result,
            meta={
                "provider": provider,
                "status": payment.status,
                "external_id": payment.external_id,
                "amount": str(payment.amount),
            },
        )

    try:
        await svc.s.commit()
    except Exception:
        if first_time:
            try:
                from services.bus.idem import release_once

                await release_once(vk, dedup_key)
            except Exception:  # noqa: BLE001
                pass
        raise
    # Уведомляем только при реальном переходе статуса и первой обработке вебхука
    if getattr(payment, "_just_transitioned", True) and first_time:
        await _notify(svc, triggers, payment)
    return payment


__all__ = ["router"]
