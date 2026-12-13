"""Контракты операционной очереди админки."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class AdminTask(BaseModel):
    """Операционная задача."""

    id: int
    created_at: datetime
    updated_at: datetime
    task_type: str
    status: str
    severity: str
    ref_type: str | None = None
    ref_id: int | None = None
    payload: dict = Field(default_factory=dict)
    required_perm: str | None = None
    last_error: str | None = None
    resolved_by: int | None = None
    resolved_at: datetime | None = None
    resolution: str | None = None
    notes: str | None = None
    handled_at: datetime | None = None
    handled_by: int | None = None
    handled_by_login: str | None = None
    handled_action: str | None = None

    # Контекст для админской таблицы: кто заказал, что за услуга, какой платёж.
    account_id: int | None = None
    account_login: str | None = None
    service_id: int | None = None
    service_name: str | None = None
    order_id: int | None = None
    payment_id: int | None = None
    payment_status: str | None = None
    payment_amount: str | None = None
    payment_currency: str | None = None
    payment_provider: str | None = None
    payment_target: str | None = None
    payment_created_at: datetime | None = None
    payment_paid_at: datetime | None = None
    payment_base_amount: str | None = None
    payment_base_currency: str | None = None
    payment_external_id: str | None = None
    payment_provider_refund_available: bool = False
    payment_balance_refund_available: bool = False
    payment_check_available: bool = False
    order_status: str | None = None
    order_price: str | None = None

    @classmethod
    def from_model(cls, m) -> "AdminTask":  # noqa: ANN001
        return cls(
            id=m.id,
            created_at=m.created_at,
            updated_at=m.updated_at,
            task_type=m.task_type,
            status=m.status,
            severity=m.severity,
            ref_type=m.ref_type,
            ref_id=m.ref_id,
            payload=m.payload or {},
            required_perm=m.required_perm,
            last_error=m.last_error,
            resolved_by=m.resolved_by,
            resolved_at=m.resolved_at,
            resolution=m.resolution,
            notes=m.notes,
            handled_at=m.handled_at,
            handled_by=m.handled_by,
            handled_action=m.handled_action,
        )


class AdminTaskResolve(BaseModel):
    """Закрыть задачу с результатом."""

    resolution: str = Field(min_length=1, max_length=64)
    notes: str | None = Field(default=None, max_length=4000)


class AdminTaskIgnore(BaseModel):
    """Проигнорировать задачу."""

    notes: str | None = Field(default=None, max_length=4000)
