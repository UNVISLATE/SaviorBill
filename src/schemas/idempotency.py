"""DTO результата разрешения Idempotency-Key в связанные сущности."""

from __future__ import annotations

from pydantic import BaseModel


class IdempotencyResolution(BaseModel):
    """Канонические id платежа/заказа и операция для ключа идемпотентности."""

    payment_id: int | None = None
    order_id: int | None = None
    operation_id: int | None = None
    target_type: str | None = None
    target_id: int | None = None
    status: str | None = None


__all__ = ["IdempotencyResolution"]
