"""Админ: выданные услуги/заказы пользователей (/api/v1/admin/orders)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.auth import get_current_acc
from dependencies.catalog import ServiceMngr, get_service_mngr
from dependencies.db import get_db_session
from dependencies.rbac import require_perm
from dependencies.usersvc import UserServicesMngr, get_usersvc_mngr
from enums import OperationKind, UsvcStatus
from lifecycle.triggers import TriggerEvent
from models.user import UserModel
from models.user_services import UserServicesModel
from schemas.operations import OperationAdmin
from schemas.orders import OrderAdmin, OrderGrant, OrderGrantQuoteIn, OrderGrantQuoteOut
from schemas.page import Page
from services.audit import audit
from services.operations import (
    create_operation,
    enqueue_operation_task,
    publish_operation_updated,
)
from services.scheduler_outbox import schedule_delivery
from services.pricing import resolve_service_order
from services.trigger_events import enqueue_trigger_event
from utils.datetime_utils import utc_now
from utils.pagination import (
    PageParams,
    apply_sort,
    page_params,
    paginate_search,
    q_param,
    sort_param,
)

router = APIRouter()

_ORDER_SORT_FIELDS = {
    "id",
    "status",
    "created_at",
    "expires_at",
    "price",
    "delivered_at",
}


class OrderAdminAction(BaseModel):
    action: Literal["stop", "start", "freeze", "unfreeze"]


@router.get(
    "",
    response_model=Page[OrderAdmin],
    dependencies=[Depends(require_perm("orders.read"))],
    summary="Orders",
    description="`q` searches product_key (exact substring, no fuzzy); "
    f"`sort` accepts {'/'.join(sorted(_ORDER_SORT_FIELDS))}.",
)
async def list_orders(
    pp: PageParams = Depends(page_params),
    q: str | None = Depends(q_param),
    sort: str | None = Depends(sort_param),
    session: AsyncSession = Depends(get_db_session),
) -> Page[OrderAdmin]:
    stmt = apply_sort(select(UserServicesModel), UserServicesModel, sort, _ORDER_SORT_FIELDS)
    if sort is None:
        stmt = stmt.order_by(UserServicesModel.id.desc())
    items, total, has_more = await paginate_search(
        session,
        stmt,
        UserServicesModel,
        OrderAdmin.from_model,
        limit=pp.limit,
        offset=pp.offset,
        q=q,
        search_fields=("product_key",),
    )
    return Page(
        items=items, total=total, limit=pp.limit, offset=pp.offset, has_more=has_more
    )


@router.get(
    "/{order_id}",
    response_model=OrderAdmin,
    dependencies=[Depends(require_perm("orders.read"))],
    summary="Order details",
)
async def get_order(
    order_id: int, session: AsyncSession = Depends(get_db_session)
) -> OrderAdmin:
    usvc = await session.get(UserServicesModel, order_id)
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order not found")
    return OrderAdmin.from_model(usvc)


@router.post(
    "/{order_id}/action",
    response_model=OperationAdmin,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_perm("orders.action"))],
    summary="Run lifecycle action on a user service",
    description="Enqueues async lifecycle action; returns 202 + operation.",
)
async def admin_order_action(
    order_id: int,
    body: OrderAdminAction,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    caller: UserModel = Depends(get_current_acc),
) -> OperationAdmin:
    usvc = await session.scalar(
        select(UserServicesModel)
        .where(UserServicesModel.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order not found")
    service = await svc_mngr.by_id(usvc.service_id)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service not found")
    if usvc.status == UsvcStatus.PROVISIONING:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "service is currently provisioning"
        )
    if service.delivery != "lua":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "lifecycle actions are not supported for key services",
        )
    op, created = await create_operation(
        session,
        account_id=usvc.account_id,
        actor_id=caller.id,
        kind=OperationKind.SERVICE_ACTION,
        target_type="user_service",
        target_id=usvc.id,
        request_payload={
            "action": body.action,
            "service_id": service.id,
            "via": "admin",
        },
    )
    if created:
        await enqueue_operation_task(
            session, op, payload={"user_svc_id": usvc.id}
        )
    await audit(
        session,
        action="order.admin_action",
        actor_id=caller.id,
        target_type="user_service",
        target_id=str(usvc.id),
        ip=request.client.host if request.client else None,
        meta={"service_id": service.id, "action": body.action, "operation_id": op.id},
    )
    await session.commit()
    response.headers["Location"] = f"/api/v1/admin/operations/jobs/{op.id}"
    await publish_operation_updated(request.app.state.valkey, op)
    return OperationAdmin.from_model(op)


@router.post(
    "/{order_id}/retry",
    response_model=OperationAdmin,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_perm("orders.action"))],
    summary="Retry delivery or provisioning poll",
    description="Enqueues async retry outbox task; returns 202 + operation.",
)
async def admin_order_retry(
    order_id: int,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    caller: UserModel = Depends(get_current_acc),
) -> OperationAdmin:
    usvc = await session.scalar(
        select(UserServicesModel)
        .where(UserServicesModel.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order not found")
    service = await svc_mngr.by_id(usvc.service_id)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service not found")
    if usvc.status not in (UsvcStatus.PROVISIONING, UsvcStatus.FAILED):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "retry is only possible for failed or provisioning services",
        )
    op, created = await create_operation(
        session,
        account_id=usvc.account_id,
        actor_id=caller.id,
        kind=OperationKind.SERVICE_RETRY,
        target_type="user_service",
        target_id=usvc.id,
        request_payload={
            "service_id": service.id,
            "source_status": usvc.status,
            "via": "admin",
        },
    )
    if created:
        await enqueue_operation_task(
            session, op, payload={"user_svc_id": usvc.id}
        )
    await audit(
        session,
        action="order.admin_retry",
        actor_id=caller.id,
        target_type="user_service",
        target_id=str(usvc.id),
        ip=request.client.host if request.client else None,
        meta={"service_id": service.id, "operation_id": op.id},
    )
    await session.commit()
    response.headers["Location"] = f"/api/v1/admin/operations/jobs/{op.id}"
    await publish_operation_updated(request.app.state.valkey, op)
    return OperationAdmin.from_model(op)


@router.post(
    "/quote",
    response_model=OrderGrantQuoteOut,
    dependencies=[Depends(require_perm("orders.create"))],
    summary="Quote service order options for manual grant",
    description="Validates grant options via resolve_service_order and returns authoritative price/duration.",
)
async def quote_grant(
    body: OrderGrantQuoteIn,
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
) -> OrderGrantQuoteOut:
    service = await svc_mngr.get_active(body.service_id)
    resolved = resolve_service_order(
        service,
        custom_amount=body.custom_amount,
        tier_code=body.tier_code,
        components=body.components,
        form=body.form,
    )
    return OrderGrantQuoteOut(
        service_id=service.id,
        price=resolved.price,
        currency=service.currency,
        duration=resolved.duration,
        order_config=resolved.order_config,
    )


@router.post(
    "/grant",
    response_model=OrderAdmin,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_perm("orders.create"))],
    summary="Grant service",
    description="Creates a pending order (optionally charging balance) and enqueues async delivery.",
)
async def grant(
    body: OrderGrant,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
    caller: UserModel = Depends(get_current_acc),
) -> OrderAdmin:
    acc = await session.get(UserModel, body.account_id)
    if acc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    service = await svc_mngr.get_active(body.service_id)
    usvc = await usvc_mngr.create(
        acc,
        service,
        params=body.params,
        custom_amount=body.custom_amount,
        tier_code=body.tier_code,
        components=body.components,
        form=body.form,
        charge=body.charge,
        deliver=False,
    )
    op, created = await create_operation(
        session,
        account_id=acc.id,
        actor_id=caller.id,
        kind=OperationKind.SERVICE_CREATE,
        target_type="user_service",
        target_id=usvc.id,
        request_payload={"service_id": service.id, "via": "admin_grant"},
    )
    if created:
        await schedule_delivery(
            session,
            usvc.id,
            utc_now(),
            payload={
                "via": "admin_grant",
                "operation_id": op.id,
                "charge": bool(body.charge),
            },
            rearm=False,
        )
    await enqueue_trigger_event(
        session,
        TriggerEvent.ORDER_CREATED,
        {
            "order": {"id": usvc.id, "service_id": service.id, "via": "admin_grant"},
            "user": {"id": acc.id, "login": acc.login},
        },
        event_id=f"order:{usvc.id}:created",
    )
    await session.commit()
    usvc._operation_id = op.id
    response.headers["Location"] = f"/api/v1/admin/orders/{usvc.id}"
    await publish_operation_updated(request.app.state.valkey, op)
    return OrderAdmin.from_model(usvc)


__all__ = ["router"]
