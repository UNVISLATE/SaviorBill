"""Активация промокодов."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from dependencies.auth import get_current_acc
from dependencies.catalog import ServiceMngr, get_service_mngr
from dependencies.promo import PromoCodesMngr, get_promo_mngr
from dependencies.ratelimit import LimitKind, rate_limit
from dependencies.usersvc import UserServicesMngr, get_usersvc_mngr
from enums import OperationKind, PromoKind
from lifecycle.triggers import TriggerEvent
from models.user import UserModel
from schemas.promo import PromoRedeem, PromoResult, PromoQuote
from services.operations import create_operation, enqueue_operation_task
from services.scheduler_outbox import schedule_delivery
from services.trigger_events import enqueue_trigger_event
from utils.datetime_utils import utc_now

router = APIRouter(prefix="/api/v1/promocodes", tags=["promocodes"])


@router.get(
    "/{code}/quote",
    response_model=PromoQuote,
    summary="Preview discount for a service",
    description="Non-mutating preview of the discount a code would give for a service.",
    dependencies=[
        Depends(rate_limit("promocodes.quote", LimitKind.SENSITIVE, require_auth=True))
    ],
)
async def quote(
    code: str,
    service_id: int = Query(description="Service ID to quote the discount for"),
    acc: UserModel = Depends(get_current_acc),
    promo_mngr: PromoCodesMngr = Depends(get_promo_mngr),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
) -> PromoQuote:
    service = await svc_mngr.get_active(service_id)
    valid, discount, reason = await promo_mngr.quote_for(code, service, acc)
    return PromoQuote(
        valid=valid,
        code=code,
        service_id=service_id,
        price=service.price,
        discount=discount,
        final_price=service.price - discount,
        reason=reason,
    )


@router.post(
    "/redeem",
    response_model=PromoResult,
    summary="Redeem promo code",
    description="Redeems `bonus` and `service` promo codes. Use discount codes when ordering a service.",
    dependencies=[Depends(rate_limit("promocodes.redeem", LimitKind.SENSITIVE, require_auth=True))],
)
async def redeem(
    body: PromoRedeem,
    request: Request,
    response: Response,
    acc: UserModel = Depends(get_current_acc),
    promo_mngr: PromoCodesMngr = Depends(get_promo_mngr),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
) -> PromoResult:
    promo = await promo_mngr.load_valid(body.code, acc)
    catalog = await promo_mngr.catalog_of(promo)

    if catalog.kind == PromoKind.BONUS:
        added = await promo_mngr.apply_bonus(catalog, acc)
        await promo_mngr.record_use(promo, acc)
        await promo_mngr.s.commit()
        return PromoResult(kind="bonus", message="bonus credited", bonus_added=added)

    if catalog.kind == PromoKind.SERVICE:
        if not catalog.service_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "catalog service not set")
        service = await svc_mngr.get_active(catalog.service_id)
        order = await usvc_mngr.create(
            acc, service, discount=service.price, deliver=False
        )
        order.private_data = {**(order.private_data or {}), "promocode_id": promo.id}
        await promo_mngr.reserve(
            promo,
            acc,
            order.id,
            ttl_sec=request.app.state.settings.PROMO_RESERVATION_TTL_SEC,
        )
        op, created = await create_operation(
            usvc_mngr.s,
            account_id=acc.id,
            actor_id=acc.id,
            kind=OperationKind.PROMO_REDEEM_SERVICE,
            target_type="user_service",
            target_id=order.id,
            request_payload={"service_id": service.id, "via": "promo"},
        )
        if created:
            await schedule_delivery(
                usvc_mngr.s,
                order.id,
                utc_now(),
                payload={"via": "promo", "operation_id": op.id},
                rearm=False,
            )
        await enqueue_trigger_event(
            usvc_mngr.s,
            TriggerEvent.ORDER_CREATED,
            {
                "order": {"id": order.id, "service_id": service.id, "via": "promo"},
                "user": {"id": acc.id, "login": acc.login},
            },
            event_id=f"order:{order.id}:created",
        )
        await usvc_mngr.s.commit()
        response.status_code = status.HTTP_201_CREATED
        response.headers["Location"] = f"/api/v1/user/services/{order.id}"
        return PromoResult(
            kind="service",
            message="service delivery queued",
            order_id=order.id,
            operation_id=op.id,
            status=order.status,
        )

    raise HTTPException(
        status.HTTP_400_BAD_REQUEST,
        "discount promo code must be used when ordering a service",
    )


__all__ = ["router"]
