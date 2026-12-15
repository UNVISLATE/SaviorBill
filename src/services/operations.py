"""Durable operations: создание, идемпотентность, outbox и события статуса."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

import valkey.asyncio as valkey
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from enums import OperationStatus
from models.operations import OperationModel
from services.account_events import publish_account_event
from services.scheduler_outbox import ScheduledTasksMngr
from utils.datetime_utils import utc_now

ACTIVE_STATUSES = OperationStatus.ACTIVE


def hash_operation_request(payload: Any) -> str:
    """Стабильный sha256 запроса для сверки Idempotency-Key."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def find_operation_by_idempotency(
    session: AsyncSession,
    *,
    account_id: int,
    kind: str,
    idempotency_key: str,
) -> OperationModel | None:
    return await session.scalar(
        select(OperationModel).where(
            OperationModel.account_id == account_id,
            OperationModel.kind == kind,
            OperationModel.idempotency_key == idempotency_key,
        )
    )


async def create_operation(
    session: AsyncSession,
    *,
    account_id: int,
    actor_id: int | None,
    kind: str,
    target_type: str,
    target_id: int | None,
    request_payload: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    request_hash: str | None = None,
) -> tuple[OperationModel, bool]:
    """Создать операцию или вернуть существующую по Idempotency-Key.

    :return: ``(operation, created)``; ``created=False`` — повтор по тому же
        Idempotency-Key (с тем же request_hash). Конфликт активной операции над
        тем же target или другой request_hash даёт 409.
    """
    if idempotency_key is not None:
        existing = await find_operation_by_idempotency(
            session,
            account_id=account_id,
            kind=kind,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            if request_hash and existing.request_hash and existing.request_hash != request_hash:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Idempotency-Key was already used with a different request",
                )
            return existing, False

    active_stmt = select(OperationModel).where(
        OperationModel.target_type == target_type,
        OperationModel.target_id == target_id if target_id is not None else OperationModel.target_id.is_(None),
        OperationModel.status.in_(ACTIVE_STATUSES),
    )
    active = await session.scalar(active_stmt)
    if active is not None:
        if idempotency_key and active.idempotency_key == idempotency_key:
            return active, False
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "another operation for this target is already in progress",
        )

    op = OperationModel(
        account_id=account_id,
        actor_id=actor_id,
        kind=kind,
        target_type=target_type,
        target_id=target_id,
        status=OperationStatus.PENDING,
        request_payload=dict(request_payload or {}),
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    session.add(op)
    await session.flush()
    return op, True


async def enqueue_operation_task(
    session: AsyncSession,
    op: OperationModel,
    *,
    run_at: datetime | None = None,
    max_attempts: int = 5,
    dedup_key: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    """Положить задачу исполнения операции в transactional outbox."""
    body = {"operation_id": int(op.id), "kind": op.kind, **(payload or {})}
    await ScheduledTasksMngr(session).upsert(
        dedup_key=dedup_key or f"op:{op.id}",
        task_kind="operation",
        ref_id=int(op.id),
        run_at=run_at or utc_now(),
        payload=body,
        max_attempts=max_attempts,
        rearm=True,
    )


def mark_operation_processing(op: OperationModel) -> None:
    op.status = OperationStatus.PROCESSING
    if op.started_at is None:
        op.started_at = utc_now()
    op.updated_at = utc_now()


def finish_operation(
    op: OperationModel,
    *,
    status: str,
    result_payload: dict[str, Any] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    op.status = status
    if result_payload is not None:
        op.result_payload = dict(result_payload)
    op.error_code = error_code
    op.error_message = error_message
    if status in OperationStatus.TERMINAL:
        op.finished_at = utc_now()
    op.updated_at = utc_now()


async def publish_operation_updated(
    vk: valkey.Valkey | None,
    op: OperationModel,
) -> bool:
    """Best-effort SSE-подсказка operation.updated; истина остаётся в PostgreSQL."""
    if vk is None or op.account_id is None:
        return False
    data: dict[str, Any] = {
        "operation_id": int(op.id),
        "kind": str(op.kind),
        "status": str(op.status),
        "target_type": str(op.target_type),
        "target_id": int(op.target_id) if op.target_id is not None else None,
    }
    if op.error_code:
        data["error_code"] = op.error_code
    if op.result_payload:
        data["result"] = dict(op.result_payload)
    return await publish_account_event(vk, int(op.account_id), "operation.updated", data)


async def cancel_active_operations(
    session: AsyncSession,
    *,
    target_type: str,
    target_id: int,
    error_code: str = "target_cancelled",
    error_message: str | None = None,
) -> list[OperationModel]:
    """Завершить активные операции цели как cancelled (например, при отмене заказа)."""
    rows = list(
        (
            await session.scalars(
                select(OperationModel)
                .where(
                    OperationModel.target_type == target_type,
                    OperationModel.target_id == target_id,
                    OperationModel.status.in_(ACTIVE_STATUSES),
                )
                .with_for_update()
            )
        ).all()
    )
    for op in rows:
        finish_operation(
            op,
            status=OperationStatus.CANCELLED,
            error_code=error_code,
            error_message=error_message,
        )
    if rows:
        await session.flush()
    return rows


async def latest_operation_for_target(
    session: AsyncSession,
    *,
    target_type: str,
    target_id: int,
    kinds: tuple[str, ...] | None = None,
) -> OperationModel | None:
    stmt = select(OperationModel).where(
        OperationModel.target_type == target_type,
        OperationModel.target_id == target_id,
    )
    if kinds:
        stmt = stmt.where(OperationModel.kind.in_(kinds))
    stmt = stmt.order_by(OperationModel.id.desc()).limit(1)
    return await session.scalar(stmt)


__all__ = [
    "ACTIVE_STATUSES",
    "hash_operation_request",
    "find_operation_by_idempotency",
    "create_operation",
    "enqueue_operation_task",
    "mark_operation_processing",
    "finish_operation",
    "publish_operation_updated",
    "cancel_active_operations",
    "latest_operation_for_target",
]
