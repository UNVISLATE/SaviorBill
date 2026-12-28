"""Server-side in-app notifications: audience, delivery, read state, cleanup."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import valkey.asyncio as valkey
from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import joinedload

from models.notifications import (
    AccountNotificationModel,
    NotificationModel,
)
from models.user import UserModel
from schemas.notifications import AudienceSpec, NotificationCreate
from services.account_events import publish_account_event
from services.scheduler_outbox import ScheduledTasksMngr
from utils.datetime_utils import utc_now

log = logging.getLogger("saviorbill.notifications")

RETENTION_DAYS_KEY = "notifications.retention_days"
SYSTEM_EVENTS_KEY = "notifications.system_events"
DEFAULT_RETENTION_DAYS = 3
SYSTEM_EVENT_KEYS = [
    "payment.updated",
    "order.created",
    "order.updated",
    "operation.updated",
]
DEFAULT_SYSTEM_EVENTS: dict[str, bool] = {key: True for key in SYSTEM_EVENT_KEYS}
TASK_KIND = "notif_send"
TASK_DEDUP_PREFIX = "notif"


def ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def task_dedup_key(notification_id: int) -> str:
    return f"{TASK_DEDUP_PREFIX}:{int(notification_id)}"


async def get_retention_days(settings) -> int:  # noqa: ANN001
    raw = await settings.get(RETENTION_DAYS_KEY, str(DEFAULT_RETENTION_DAYS))
    try:
        days = int(str(raw).strip())
    except (TypeError, ValueError):
        days = DEFAULT_RETENTION_DAYS
    return max(1, min(days, 3650))


async def get_system_events(settings) -> dict[str, bool]:  # noqa: ANN001
    raw = await settings.get(SYSTEM_EVENTS_KEY)
    parsed: dict[str, Any] = {}
    if isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
            if isinstance(decoded, dict):
                parsed = decoded
        except ValueError:
            parsed = {}
    elif isinstance(raw, dict):
        parsed = raw
    out = dict(DEFAULT_SYSTEM_EVENTS)
    for key in SYSTEM_EVENT_KEYS:
        if key in parsed:
            out[key] = bool(parsed[key])
    return out


async def get_notification_settings(settings) -> dict[str, Any]:  # noqa: ANN001
    return {
        "retention_days": await get_retention_days(settings),
        "system_events": await get_system_events(settings),
        "available_events": list(SYSTEM_EVENT_KEYS),
    }


def _validate_schedule(
    scheduled_at: datetime | None,
    recurrence: str,
    repeat_until: datetime | None,
    expires_at: datetime | None,
) -> tuple[datetime | None, datetime | None, datetime | None]:
    sched = ensure_utc(scheduled_at)
    until = ensure_utc(repeat_until)
    expires = ensure_utc(expires_at)
    if recurrence == "daily":
        if sched is None:
            sched = utc_now()
        if until is not None and until < sched:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "repeat_until must be after scheduled_at",
            )
    elif until is not None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "repeat_until requires recurrence=daily",
        )
    if expires is not None and expires <= utc_now():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "expires_at must be in the future",
        )
    return sched, until, expires


async def create_notification_definition(
    session: AsyncSession,
    data: NotificationCreate,
    *,
    created_by: int | None,
) -> NotificationModel:
    now = utc_now()
    scheduled, repeat_until, expires_at = _validate_schedule(
        data.scheduled_at, data.recurrence, data.repeat_until, data.expires_at
    )
    run_at = scheduled or now
    status_value = "scheduled" if scheduled is not None and scheduled > now else "sending"
    row = NotificationModel(
        title=data.title,
        body=data.body,
        link=data.link,
        category=data.category,
        toast=data.toast,
        audience=data.audience.model_dump(mode="json"),
        scheduled_at=run_at if data.recurrence == "daily" else scheduled,
        recurrence=data.recurrence,
        repeat_until=repeat_until,
        expires_at=expires_at,
        status=status_value,
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    await session.flush()
    await ScheduledTasksMngr(session).upsert(
        dedup_key=task_dedup_key(row.id),
        task_kind=TASK_KIND,
        ref_id=row.id,
        run_at=run_at,
        payload={"run_id": run_at.isoformat()},
        max_attempts=5,
        rearm=True,
    )
    return row


async def cancel_notification_definition(
    session: AsyncSession, row: NotificationModel
) -> NotificationModel:
    if row.status in ("sent", "cancelled"):
        raise HTTPException(status.HTTP_409_CONFLICT, "notification already finished")
    row.status = "cancelled"
    row.updated_at = utc_now()
    await ScheduledTasksMngr(session).cancel(task_dedup_key(row.id))
    await session.flush()
    return row


async def delete_notification_definition(
    session: AsyncSession, row: NotificationModel
) -> None:
    await ScheduledTasksMngr(session).cancel(task_dedup_key(row.id))
    await session.delete(row)
    await session.flush()


async def notification_stats(
    session: AsyncSession, notification_id: int
) -> tuple[int, int, int]:
    total = await session.scalar(
        select(func.count())
        .select_from(AccountNotificationModel)
        .where(AccountNotificationModel.notification_id == notification_id)
    )
    seen = await session.scalar(
        select(func.count())
        .select_from(AccountNotificationModel)
        .where(
            AccountNotificationModel.notification_id == notification_id,
            AccountNotificationModel.seen_at.is_not(None),
        )
    )
    read = await session.scalar(
        select(func.count())
        .select_from(AccountNotificationModel)
        .where(
            AccountNotificationModel.notification_id == notification_id,
            AccountNotificationModel.read_at.is_not(None),
        )
    )
    return int(total or 0), int(seen or 0), int(read or 0)


async def resolve_audience(session: AsyncSession, audience: dict | AudienceSpec) -> list[UserModel]:
    spec = audience if isinstance(audience, AudienceSpec) else AudienceSpec.model_validate(audience or {})
    stmt = select(UserModel).options(joinedload(UserModel.role))
    if spec.mode == "accounts":
        if not spec.account_ids:
            return []
        stmt = stmt.where(UserModel.id.in_(spec.account_ids))
    elif spec.mode == "roles":
        if not spec.role_ids:
            return []
        stmt = stmt.where(UserModel.role_id.in_(spec.role_ids))
    elif spec.mode == "filters":
        filters = spec.filters
        if filters.role_ids:
            stmt = stmt.where(UserModel.role_id.in_(filters.role_ids))
        if filters.email_verified is True:
            stmt = stmt.where(UserModel.email_verified_at.is_not(None))
        elif filters.email_verified is False:
            stmt = stmt.where(UserModel.email_verified_at.is_(None))
        if filters.registered_after is not None:
            stmt = stmt.where(UserModel.created_at >= ensure_utc(filters.registered_after))
        if filters.registered_before is not None:
            stmt = stmt.where(UserModel.created_at <= ensure_utc(filters.registered_before))
    stmt = stmt.order_by(UserModel.id)
    rows = list(await session.scalars(stmt))
    custom_filter = spec.filters.custom_public if spec.mode == "filters" else None
    result: list[UserModel] = []
    for acc in rows:
        if not acc.is_active:
            continue
        if custom_filter:
            cp = acc.custom_public if isinstance(acc.custom_public, dict) else {}
            if not all(cp.get(str(k)) == v for k, v in custom_filter.items()):
                continue
        result.append(acc)
    return result


async def preview_audience(session: AsyncSession, audience: dict | AudienceSpec) -> tuple[int, list[str]]:
    recipients = await resolve_audience(session, audience)
    return len(recipients), [str(acc.login) for acc in recipients[:10]]


def notification_event_payload(row: AccountNotificationModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "title": row.title,
        "body": row.body,
        "link": row.link,
        "category": row.category,
        "toast": bool(row.toast),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "seen_at": row.seen_at.isoformat() if row.seen_at else None,
        "read_at": row.read_at.isoformat() if row.read_at else None,
    }


async def publish_notification_created(
    vk: valkey.Valkey, row: AccountNotificationModel
) -> bool:
    return await publish_account_event(
        vk,
        int(row.account_id),
        "notification.created",
        notification_event_payload(row),
        event_id=f"notification:{row.id}",
    )


def _run_hash(run_id: str) -> str:
    return hashlib.sha256(str(run_id).encode()).hexdigest()[:16]


async def deliver_notification_definition(
    session: AsyncSession,
    definition: NotificationModel,
    settings,  # noqa: ANN001
    *,
    run_id: str,
) -> list[AccountNotificationModel]:
    if definition.status == "cancelled":
        return []
    now = utc_now()
    if definition.expires_at is not None and ensure_utc(definition.expires_at) <= now:
        return []
    retention_days = await get_retention_days(settings)
    expires_at = ensure_utc(definition.expires_at) or (now + timedelta(days=retention_days))
    recipients = await resolve_audience(session, definition.audience or {})
    run_hash = _run_hash(run_id)
    created: list[AccountNotificationModel] = []
    for acc in recipients:
        dedup = f"n:{definition.id}:{acc.id}:{run_hash}"[:128]
        existing = await session.scalar(
            select(AccountNotificationModel.id).where(
                AccountNotificationModel.account_id == acc.id,
                AccountNotificationModel.dedup_key == dedup,
            )
        )
        if existing is not None:
            continue
        row = AccountNotificationModel(
            notification_id=definition.id,
            account_id=acc.id,
            title=definition.title,
            body=definition.body,
            link=definition.link,
            category=definition.category,
            toast=bool(definition.toast),
            dedup_key=dedup,
            created_at=now,
            expires_at=expires_at,
        )
        session.add(row)
        created.append(row)
    await session.flush()
    return created


async def list_user_notifications(
    session: AsyncSession,
    account_id: int,
    *,
    limit: int = 50,
    offset: int = 0,
    unread_only: bool = False,
) -> tuple[list[AccountNotificationModel], int, int, int]:
    now = utc_now()
    base = select(AccountNotificationModel).where(
        AccountNotificationModel.account_id == account_id,
        AccountNotificationModel.expires_at > now,
    )
    if unread_only:
        base = base.where(AccountNotificationModel.read_at.is_(None))
    total = int(
        await session.scalar(
            select(func.count()).select_from(base.order_by(None).subquery())
        )
        or 0
    )
    rows = list(
        await session.scalars(
            base.order_by(
                AccountNotificationModel.created_at.desc(),
                AccountNotificationModel.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    )
    unread = int(
        await session.scalar(
            select(func.count())
            .select_from(AccountNotificationModel)
            .where(
                AccountNotificationModel.account_id == account_id,
                AccountNotificationModel.expires_at > now,
                AccountNotificationModel.read_at.is_(None),
            )
        )
        or 0
    )
    unseen = int(
        await session.scalar(
            select(func.count())
            .select_from(AccountNotificationModel)
            .where(
                AccountNotificationModel.account_id == account_id,
                AccountNotificationModel.expires_at > now,
                AccountNotificationModel.seen_at.is_(None),
            )
        )
        or 0
    )
    return rows, total, unread, unseen


async def _get_account_notification(
    session: AsyncSession, account_id: int, notification_id: int
) -> AccountNotificationModel | None:
    return await session.scalar(
        select(AccountNotificationModel)
        .where(
            AccountNotificationModel.id == notification_id,
            AccountNotificationModel.account_id == account_id,
            AccountNotificationModel.expires_at > utc_now(),
        )
        .with_for_update()
    )


async def mark_notification_seen(
    session: AsyncSession, account_id: int, notification_id: int
) -> AccountNotificationModel | None:
    row = await _get_account_notification(session, account_id, notification_id)
    if row is None:
        return None
    if row.seen_at is None:
        row.seen_at = utc_now()
        await session.flush()
    return row


async def mark_notification_read(
    session: AsyncSession, account_id: int, notification_id: int
) -> AccountNotificationModel | None:
    row = await _get_account_notification(session, account_id, notification_id)
    if row is None:
        return None
    now = utc_now()
    if row.seen_at is None:
        row.seen_at = now
    if row.read_at is None:
        row.read_at = now
    await session.flush()
    return row


async def mark_all_notifications_read(session: AsyncSession, account_id: int) -> int:
    now = utc_now()
    result = await session.execute(
        update(AccountNotificationModel)
        .where(
            AccountNotificationModel.account_id == account_id,
            AccountNotificationModel.expires_at > now,
            AccountNotificationModel.read_at.is_(None),
        )
        .values(seen_at=func.coalesce(AccountNotificationModel.seen_at, now), read_at=now)
    )
    return int(result.rowcount or 0)


async def cleanup_expired_notifications(session: AsyncSession) -> int:
    result = await session.execute(
        delete(AccountNotificationModel).where(AccountNotificationModel.expires_at <= utc_now())
    )
    return int(result.rowcount or 0)


class NotificationCleaner:
    """Periodic removal of expired account notifications."""

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], interval_sec: int = 300
    ) -> None:
        self.sm = sessionmaker
        self.interval_sec = max(30, int(interval_sec))
        self._task: asyncio.Task | None = None
        self._stopped = False

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="notifications-cleaner")

    async def stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while not self._stopped:
            try:
                async with self.sm() as session:
                    removed = await cleanup_expired_notifications(session)
                    await session.commit()
                if removed:
                    log.info("notifications cleanup removed %d entries", removed)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - cleaner must keep running
                log.exception("notifications cleanup failed")
            try:
                await asyncio.sleep(self.interval_sec)
            except asyncio.CancelledError:
                raise


__all__ = [
    "RETENTION_DAYS_KEY",
    "SYSTEM_EVENTS_KEY",
    "DEFAULT_RETENTION_DAYS",
    "SYSTEM_EVENT_KEYS",
    "DEFAULT_SYSTEM_EVENTS",
    "TASK_KIND",
    "ensure_utc",
    "task_dedup_key",
    "get_retention_days",
    "get_system_events",
    "get_notification_settings",
    "create_notification_definition",
    "cancel_notification_definition",
    "delete_notification_definition",
    "notification_stats",
    "resolve_audience",
    "preview_audience",
    "notification_event_payload",
    "publish_notification_created",
    "deliver_notification_definition",
    "list_user_notifications",
    "mark_notification_seen",
    "mark_notification_read",
    "mark_all_notifications_read",
    "cleanup_expired_notifications",
    "NotificationCleaner",
]
