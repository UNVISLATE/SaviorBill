"""User API for server-side in-app notifications (/api/v1/user/notifications)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.auth import get_current_acc
from dependencies.db import get_db_session
from dependencies.rbac import require_perm
from models.user import UserModel
from schemas.notifications import UserNotificationOut, UserNotificationsPage
from services.notifications import (
    list_user_notifications,
    mark_all_notifications_read,
    mark_notification_read,
    mark_notification_seen,
)

router = APIRouter(prefix="/notifications", tags=["user: notifications"])


@router.get(
    "",
    response_model=UserNotificationsPage,
    dependencies=[Depends(require_perm("user.profile.read"))],
    summary="Current account notifications",
)
async def list_my_notifications(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    unread_only: bool = Query(default=False),
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> UserNotificationsPage:
    rows, total, unread, unseen = await list_user_notifications(
        session,
        int(acc.id),
        limit=limit,
        offset=offset,
        unread_only=unread_only,
    )
    return UserNotificationsPage(
        items=[UserNotificationOut.from_model(row) for row in rows],
        total=total,
        unread_count=unread,
        unseen_count=unseen,
    )


@router.post(
    "/read-all",
    dependencies=[Depends(require_perm("user.profile.read"))],
    summary="Mark all notifications as read",
)
async def read_all_notifications(
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, int]:
    updated = await mark_all_notifications_read(session, int(acc.id))
    await session.commit()
    return {"updated": updated}


@router.post(
    "/{notification_id}/seen",
    response_model=UserNotificationOut,
    dependencies=[Depends(require_perm("user.profile.read"))],
    summary="Mark notification as seen",
)
async def seen_notification(
    notification_id: int,
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> UserNotificationOut:
    row = await mark_notification_seen(session, int(acc.id), notification_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "notification not found")
    await session.commit()
    return UserNotificationOut.from_model(row)


@router.post(
    "/{notification_id}/read",
    response_model=UserNotificationOut,
    dependencies=[Depends(require_perm("user.profile.read"))],
    summary="Mark notification as read",
)
async def read_notification(
    notification_id: int,
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> UserNotificationOut:
    row = await mark_notification_read(session, int(acc.id), notification_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "notification not found")
    await session.commit()
    return UserNotificationOut.from_model(row)


__all__ = ["router"]
