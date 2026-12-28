"""Pydantic schemas for notifications."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from models.notifications import AccountNotificationModel, NotificationModel


NotificationCategory = Literal["info", "promo", "system"]
Recurrence = Literal["none", "daily"]
AudienceMode = Literal["all", "roles", "accounts", "filters"]


class AudienceFilters(BaseModel):
    role_ids: list[int] | None = None
    email_verified: bool | None = None
    registered_after: datetime | None = None
    registered_before: datetime | None = None
    custom_public: dict[str, Any] | None = None


class AudienceSpec(BaseModel):
    mode: AudienceMode = "all"
    role_ids: list[int] = Field(default_factory=list, max_length=500)
    account_ids: list[int] = Field(default_factory=list, max_length=20_000)
    filters: AudienceFilters = Field(default_factory=AudienceFilters)


class NotificationCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    body: str = Field(min_length=1, max_length=4000)
    link: str | None = Field(default=None, max_length=512)
    category: NotificationCategory = "info"
    toast: bool = True
    audience: AudienceSpec = Field(default_factory=AudienceSpec)
    scheduled_at: datetime | None = None
    recurrence: Recurrence = "none"
    repeat_until: datetime | None = None
    expires_at: datetime | None = None

    @field_validator("link")
    @classmethod
    def _validate_link(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        clean = value.strip()
        if not (clean.startswith("/") or clean.startswith("http://") or clean.startswith("https://")):
            raise ValueError("link must be a relative path or http(s) URL")
        return clean

    @field_validator("title", "body")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("must not be empty")
        return clean


class NotificationOut(BaseModel):
    id: int
    title: str
    body: str
    link: str | None
    category: str
    toast: bool
    audience: dict[str, Any]
    scheduled_at: datetime | None
    recurrence: str
    repeat_until: datetime | None
    expires_at: datetime | None
    status: str
    created_by: int | None
    created_at: datetime
    updated_at: datetime
    sent_at: datetime | None
    last_run_at: datetime | None
    delivered_count: int = 0
    seen_count: int = 0
    read_count: int = 0

    @classmethod
    def from_model(
        cls,
        row: NotificationModel,
        *,
        delivered_count: int = 0,
        seen_count: int = 0,
        read_count: int = 0,
    ) -> "NotificationOut":
        return cls(
            id=row.id,
            title=row.title,
            body=row.body,
            link=row.link,
            category=row.category,
            toast=row.toast,
            audience=dict(row.audience or {}),
            scheduled_at=row.scheduled_at,
            recurrence=row.recurrence,
            repeat_until=row.repeat_until,
            expires_at=row.expires_at,
            status=row.status,
            created_by=row.created_by,
            created_at=row.created_at,
            updated_at=row.updated_at,
            sent_at=row.sent_at,
            last_run_at=row.last_run_at,
            delivered_count=delivered_count,
            seen_count=seen_count,
            read_count=read_count,
        )


class AudiencePreviewRequest(BaseModel):
    audience: AudienceSpec = Field(default_factory=AudienceSpec)


class AudiencePreviewOut(BaseModel):
    count: int
    sample_logins: list[str] = Field(default_factory=list)


class NotificationSettingsOut(BaseModel):
    retention_days: int
    system_events: dict[str, bool]
    available_events: list[str]


class NotificationSettingsPatch(BaseModel):
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    system_events: dict[str, bool] | None = None


class UserNotificationOut(BaseModel):
    id: int
    title: str
    body: str
    link: str | None
    category: str
    toast: bool
    created_at: datetime
    expires_at: datetime
    seen_at: datetime | None
    read_at: datetime | None

    @classmethod
    def from_model(cls, row: AccountNotificationModel) -> "UserNotificationOut":
        return cls(
            id=row.id,
            title=row.title,
            body=row.body,
            link=row.link,
            category=row.category,
            toast=row.toast,
            created_at=row.created_at,
            expires_at=row.expires_at,
            seen_at=row.seen_at,
            read_at=row.read_at,
        )


class UserNotificationsPage(BaseModel):
    items: list[UserNotificationOut]
    total: int
    unread_count: int
    unseen_count: int


class NotificationCancelOut(BaseModel):
    status: str


__all__ = [
    "AudienceFilters",
    "AudienceSpec",
    "NotificationCreate",
    "NotificationOut",
    "AudiencePreviewRequest",
    "AudiencePreviewOut",
    "NotificationSettingsOut",
    "NotificationSettingsPatch",
    "UserNotificationOut",
    "UserNotificationsPage",
    "NotificationCancelOut",
]
