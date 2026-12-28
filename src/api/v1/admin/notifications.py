"""Admin API for in-app notifications (/api/v1/admin/notifications)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.auth import get_current_acc
from dependencies.db import get_db_session
from dependencies.rbac import require_perm
from dependencies.settings import SystemSettingsMngr, get_settings_mngr
from models.notifications import AccountNotificationModel, NotificationMngr, NotificationModel
from models.user import UserModel
from schemas.notifications import (
    AudiencePreviewOut,
    AudiencePreviewRequest,
    NotificationCancelOut,
    NotificationCreate,
    NotificationOut,
    NotificationSettingsOut,
    NotificationSettingsPatch,
)
from schemas.page import Page
from security.rbac import reg_perm
from services.audit import audit
from services.notifications import (
    SYSTEM_EVENT_KEYS,
    SYSTEM_EVENTS_KEY,
    RETENTION_DAYS_KEY,
    cancel_notification_definition,
    create_notification_definition,
    delete_notification_definition,
    get_notification_settings,
    notification_stats,
    preview_audience,
)
from utils.pagination import PageParams, page_params

router = APIRouter()

reg_perm("notifications.read")
reg_perm("notifications.manage")


@router.get(
    "/settings",
    response_model=NotificationSettingsOut,
    dependencies=[Depends(require_perm("notifications.read"))],
    summary="Notification settings",
)
async def get_settings(
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> NotificationSettingsOut:
    return NotificationSettingsOut(**(await get_notification_settings(settings)))


@router.put(
    "/settings",
    response_model=NotificationSettingsOut,
    summary="Update notification settings",
)
async def update_settings(
    body: NotificationSettingsPatch,
    request: Request,
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
    acc: UserModel = Depends(require_perm("notifications.manage")),
) -> NotificationSettingsOut:
    if body.retention_days is not None:
        await settings.set(RETENTION_DAYS_KEY, str(body.retention_days))
    if body.system_events is not None:
        current = dict((await get_notification_settings(settings))["system_events"])
        for key in SYSTEM_EVENT_KEYS:
            if key in body.system_events:
                current[key] = bool(body.system_events[key])
        await settings.set(SYSTEM_EVENTS_KEY, json.dumps(current))
    await audit(
        settings.s,
        action="notifications.settings.update",
        actor_id=acc.id,
        actor_role=acc.role.name if acc.role else None,
        target_type="notifications",
        target_id=None,
        ip=request.client.host if request.client else None,
        meta={
            "retention_days": body.retention_days,
            "system_events": sorted(body.system_events.keys()) if body.system_events else None,
        },
    )
    await settings.s.commit()
    return NotificationSettingsOut(**(await get_notification_settings(settings)))


@router.post(
    "/audience/preview",
    response_model=AudiencePreviewOut,
    dependencies=[Depends(require_perm("notifications.read"))],
    summary="Preview notification audience",
)
async def preview_audience_route(
    body: AudiencePreviewRequest,
    session: AsyncSession = Depends(get_db_session),
) -> AudiencePreviewOut:
    count, logins = await preview_audience(session, body.audience)
    return AudiencePreviewOut(count=count, sample_logins=logins)


@router.get(
    "",
    response_model=Page[NotificationOut],
    dependencies=[Depends(require_perm("notifications.read"))],
    summary="List notifications",
)
async def list_notifications(
    pp: PageParams = Depends(page_params),
    session: AsyncSession = Depends(get_db_session),
) -> Page[NotificationOut]:
    total = int(
        await session.scalar(select(func.count()).select_from(NotificationModel)) or 0
    )
    rows = list(
        await session.scalars(
            select(NotificationModel)
            .order_by(NotificationModel.id.desc())
            .limit(pp.limit)
            .offset(pp.offset)
        )
    )
    items: list[NotificationOut] = []
    for row in rows:
        delivered, seen, read = await notification_stats(session, row.id)
        items.append(
            NotificationOut.from_model(
                row,
                delivered_count=delivered,
                seen_count=seen,
                read_count=read,
            )
        )
    return Page(
        items=items,
        total=total,
        limit=pp.limit,
        offset=pp.offset,
        has_more=pp.offset + len(items) < total,
    )


@router.post(
    "",
    response_model=NotificationOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create notification",
)
async def create_notification(
    body: NotificationCreate,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    acc: UserModel = Depends(require_perm("notifications.manage")),
) -> NotificationOut:
    row = await create_notification_definition(session, body, created_by=acc.id)
    await audit(
        session,
        action="notifications.create",
        actor_id=acc.id,
        actor_role=acc.role.name if acc.role else None,
        target_type="notification",
        target_id=str(row.id),
        ip=request.client.host if request.client else None,
        meta={"category": row.category, "status": row.status},
    )
    await session.commit()
    return NotificationOut.from_model(row)


@router.get(
    "/{notification_id}",
    response_model=NotificationOut,
    dependencies=[Depends(require_perm("notifications.read"))],
    summary="Get notification",
)
async def get_notification(
    notification_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> NotificationOut:
    row = await NotificationMngr(session).by_id(notification_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "notification not found")
    delivered, seen, read = await notification_stats(session, row.id)
    return NotificationOut.from_model(
        row, delivered_count=delivered, seen_count=seen, read_count=read
    )


@router.post(
    "/{notification_id}/cancel",
    response_model=NotificationCancelOut,
    summary="Cancel scheduled notification",
)
async def cancel_notification(
    notification_id: int,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    acc: UserModel = Depends(require_perm("notifications.manage")),
) -> NotificationCancelOut:
    row = await NotificationMngr(session).by_id(notification_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "notification not found")
    await cancel_notification_definition(session, row)
    await audit(
        session,
        action="notifications.cancel",
        actor_id=acc.id,
        actor_role=acc.role.name if acc.role else None,
        target_type="notification",
        target_id=str(row.id),
        ip=request.client.host if request.client else None,
    )
    await session.commit()
    return NotificationCancelOut(status=row.status)


@router.delete(
    "/{notification_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete notification definition",
)
async def delete_notification(
    notification_id: int,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    acc: UserModel = Depends(require_perm("notifications.manage")),
) -> None:
    row = await NotificationMngr(session).by_id(notification_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "notification not found")
    await delete_notification_definition(session, row)
    await audit(
        session,
        action="notifications.delete",
        actor_id=acc.id,
        actor_role=acc.role.name if acc.role else None,
        target_type="notification",
        target_id=str(notification_id),
        ip=request.client.host if request.client else None,
    )
    await session.commit()


__all__ = ["router"]
