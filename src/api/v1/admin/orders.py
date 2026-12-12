"""Админ: выданные услуги/заказы пользователей (/api/v1/admin/orders)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.catalog import ServiceMngr, get_service_mngr
from dependencies.db import get_db_session
from dependencies.rbac import require_perm
from dependencies.triggers import get_dispatcher
from dependencies.usersvc import UserServicesMngr, get_usersvc_mngr
from enums import UsvcStatus
from lifecycle.triggers import TriggerDispatcher, TriggerEvent
from models.user import UserModel
from models.user_services import UserServicesModel
from schemas.orders import OrderAdmin, OrderGrant
from schemas.page import Page
from services.audit import audit
from services.scheduler_outbox import (
    schedule_provision_poll,
    schedule_service_expire,
)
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
    action: Literal["stop", "start", "freeze", "unfreeze", "delete"]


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
    response_model=OrderAdmin,
    dependencies=[Depends(require_perm("orders.action"))],
    summary="Run lifecycle action on a user service",
)
async def admin_order_action(
    order_id: int,
    body: OrderAdminAction,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
) -> OrderAdmin:
    usvc = await session.scalar(
        select(UserServicesModel)
        .where(UserServicesModel.id == order_id)
        .with_for_update()
    )
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order not found")
    service = await svc_mngr.by_id(usvc.service_id)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service not found")
    acc = await session.get(UserModel, usvc.account_id)
    if acc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")

    await usvc_mngr.run_action(usvc, service, acc, body.action)
    await audit(
        session,
        action="order.admin_action",
        target_type="user_service",
        target_id=str(usvc.id),
        ip=request.client.host if request.client else None,
        meta={"service_id": service.id, "action": body.action},
    )
    await session.commit()
    return OrderAdmin.from_model(usvc)


@router.post(
    "/{order_id}/retry",
    response_model=OrderAdmin,
    dependencies=[Depends(require_perm("orders.action"))],
    summary="Retry delivery or provisioning poll",
)
async def admin_order_retry(
    order_id: int,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
) -> OrderAdmin:
    usvc = await session.scalar(
        select(UserServicesModel)
        .where(UserServicesModel.id == order_id)
        .with_for_update()
    )
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order not found")
    service = await svc_mngr.by_id(usvc.service_id)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service not found")
    acc = await session.get(UserModel, usvc.account_id)
    if acc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")

    if usvc.status == UsvcStatus.PROVISIONING:
        await schedule_provision_poll(session, usvc.id, utc_now())
        result = "provision_poll"
    elif usvc.status == UsvcStatus.FAILED:
        await usvc_mngr.deliver(usvc, service, acc)
        result = f"delivery:{usvc.status}"
    else:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "retry is only possible for failed or provisioning services",
        )

    await audit(
        session,
        action="order.admin_retry",
        target_type="user_service",
        target_id=str(usvc.id),
        ip=request.client.host if request.client else None,
        meta={"service_id": service.id, "result": result},
    )
    await session.commit()
    return OrderAdmin.from_model(usvc)


@router.post(
    "/grant",
    response_model=OrderAdmin,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_perm("orders.create"))],
    summary="Grant service",
    description="Create an order without a payment.",
)
async def grant(
    body: OrderGrant,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
    triggers: TriggerDispatcher = Depends(get_dispatcher),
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
    )
    if body.charge and usvc.status not in (UsvcStatus.ACTIVE, UsvcStatus.PROVISIONING):
        await usvc_mngr.s.rollback()
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"service delivery failed: {usvc.error}"
        )
    if usvc.status == UsvcStatus.ACTIVE and usvc.expires_at is not None:
        await schedule_service_expire(usvc_mngr.s, usvc.id, usvc.expires_at)
    await usvc_mngr.s.commit()
    await triggers.fire(
        TriggerEvent.ORDER_CREATED,
        {
            "order": {"id": usvc.id, "service_id": service.id, "via": "admin_grant"},
            "user": {"id": acc.id, "login": acc.login},
        },
    )
    return OrderAdmin.from_model(usvc)


__all__ = ["router"]
