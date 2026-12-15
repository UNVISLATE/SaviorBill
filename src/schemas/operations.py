"""DTO асинхронной операции."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class Operation(BaseModel):
    """Публичная операция владельца: статус, цель, результат/ошибка, timestamps."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    status: str
    target_type: str
    target_id: int | None = None
    result: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime

    @classmethod
    def from_model(cls, m) -> "Operation":  # noqa: ANN001
        return cls(
            id=int(m.id),
            kind=str(m.kind),
            status=str(m.status),
            target_type=str(m.target_type),
            target_id=int(m.target_id) if m.target_id is not None else None,
            result=dict(m.result_payload) if m.result_payload else None,
            error_code=m.error_code,
            error_message=m.error_message,
            created_at=m.created_at,
            started_at=m.started_at,
            finished_at=m.finished_at,
            updated_at=m.updated_at,
        )


class OperationAdmin(Operation):
    """Админская операция: владелец, актор и идемпотентность."""

    account_id: int
    actor_id: int | None = None
    request_payload: dict[str, Any] | None = None
    idempotency_key: str | None = None

    @classmethod
    def from_model(cls, m) -> "OperationAdmin":  # noqa: ANN001
        base = Operation.from_model(m)
        return cls(
            **base.model_dump(),
            account_id=int(m.account_id),
            actor_id=int(m.actor_id) if m.actor_id is not None else None,
            request_payload=dict(m.request_payload) if m.request_payload else None,
            idempotency_key=m.idempotency_key,
        )


__all__ = ["Operation", "OperationAdmin"]
