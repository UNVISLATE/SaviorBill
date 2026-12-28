"""Models for server-side in-app notifications."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from models import Base
from utils.datetime_utils import utc_now


class NotificationModel(Base):
    """Admin-created notification definition (campaign/personal/scheduled)."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    link: Mapped[str | None] = mapped_column(String(512), nullable=True)
    category: Mapped[str] = mapped_column(
        String(32), default="info", server_default="info", nullable=False
    )
    toast: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    audience: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        default=dict,
        server_default="{}",
        nullable=False,
    )
    scheduled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    recurrence: Mapped[str] = mapped_column(
        String(16), default="none", server_default="none", nullable=False
    )
    repeat_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(16), default="scheduled", server_default="scheduled", nullable=False
    )
    created_by: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        Index("ix_notifications_status", "status"),
        Index("ix_notifications_scheduled_at", "scheduled_at"),
    )


class AccountNotificationModel(Base):
    """Notification snapshot delivered to one account."""

    __tablename__ = "account_notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    notification_id: Mapped[int | None] = mapped_column(
        ForeignKey("notifications.id", ondelete="SET NULL"), nullable=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    link: Mapped[str | None] = mapped_column(String(512), nullable=True)
    category: Mapped[str] = mapped_column(
        String(32), default="info", server_default="info", nullable=False
    )
    toast: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    dedup_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("account_id", "dedup_key", name="uq_account_notifications_dedup"),
        Index("ix_account_notifications_account_created", "account_id", "created_at"),
        Index("ix_account_notifications_expires", "expires_at"),
        Index("ix_account_notifications_notification", "notification_id"),
    )


class NotificationMngr:
    """CRUD helpers for notification definitions and deliveries."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def by_id(self, notification_id: int) -> NotificationModel | None:
        return await self.s.get(NotificationModel, notification_id)

    async def list_rows(self, *, limit: int = 50, offset: int = 0) -> list[NotificationModel]:
        rows = await self.s.scalars(
            select(NotificationModel)
            .order_by(NotificationModel.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(rows)

    async def account_list(
        self, account_id: int, *, limit: int = 50, offset: int = 0
    ) -> list[AccountNotificationModel]:
        now = utc_now()
        rows = await self.s.scalars(
            select(AccountNotificationModel)
            .where(
                AccountNotificationModel.account_id == account_id,
                AccountNotificationModel.expires_at > now,
            )
            .order_by(AccountNotificationModel.created_at.desc(), AccountNotificationModel.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(rows)


__all__ = ["NotificationModel", "AccountNotificationModel", "NotificationMngr"]
