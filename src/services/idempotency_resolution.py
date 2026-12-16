"""Разрешение Idempotency-Key в платёж, заказ и операцию аккаунта."""

from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.idempotency import IdempotencyKeyModel
from models.operations import OperationModel
from models.user_payments import UserPaymentsModel
from models.user_services import UserServicesModel
from schemas.idempotency import IdempotencyResolution


def _resolution(
    *,
    payment_id: int | None,
    order_id: int | None,
    operation: OperationModel | None,
    target_type: str | None,
    target_id: int | None,
) -> IdempotencyResolution:
    return IdempotencyResolution(
        payment_id=payment_id,
        order_id=order_id,
        operation_id=int(operation.id) if operation is not None else None,
        target_type=target_type,
        target_id=target_id,
        status=operation.status if operation is not None else None,
    )


async def _latest_operation(
    session: AsyncSession,
    *,
    account_id: int,
    target_type: str,
    target_id: int,
) -> OperationModel | None:
    return await session.scalar(
        select(OperationModel)
        .where(
            OperationModel.account_id == account_id,
            OperationModel.target_type == target_type,
            OperationModel.target_id == target_id,
        )
        .order_by(OperationModel.id.desc())
        .limit(1)
    )


async def _resolve_operation(
    session: AsyncSession,
    *,
    account_id: int,
    op: OperationModel,
) -> IdempotencyResolution:
    target_type = op.target_type
    target_id = int(op.target_id) if op.target_id is not None else None
    payment_id: int | None = None
    order_id: int | None = None

    if target_type == "payment" and target_id is not None:
        payment = await session.scalar(
            select(UserPaymentsModel).where(
                UserPaymentsModel.id == target_id,
                UserPaymentsModel.account_id == account_id,
            )
        )
        if payment is not None:
            payment_id = int(payment.id)
            order_id = int(payment.user_svc_id) if payment.user_svc_id is not None else None
    elif target_type == "user_service" and target_id is not None:
        order = await session.scalar(
            select(UserServicesModel).where(
                UserServicesModel.id == target_id,
                UserServicesModel.account_id == account_id,
            )
        )
        if order is not None:
            order_id = int(order.id)

    return _resolution(
        payment_id=payment_id,
        order_id=order_id,
        operation=op,
        target_type=target_type,
        target_id=target_id,
    )


async def _resolve_idempotency_row(
    session: AsyncSession,
    *,
    account_id: int,
    row: IdempotencyKeyModel,
) -> IdempotencyResolution | None:
    if row.response_payment_id is not None:
        payment = await session.scalar(
            select(UserPaymentsModel).where(
                UserPaymentsModel.id == int(row.response_payment_id),
                UserPaymentsModel.account_id == account_id,
            )
        )
        if payment is None:
            return None
        order_id = int(payment.user_svc_id) if payment.user_svc_id is not None else None
        op = await _latest_operation(
            session,
            account_id=account_id,
            target_type="payment",
            target_id=int(payment.id),
        )
        return _resolution(
            payment_id=int(payment.id),
            order_id=order_id,
            operation=op,
            target_type="payment",
            target_id=int(payment.id),
        )

    if row.response_order_id is not None:
        order = await session.scalar(
            select(UserServicesModel).where(
                UserServicesModel.id == int(row.response_order_id),
                UserServicesModel.account_id == account_id,
            )
        )
        if order is None:
            return None
        op = await _latest_operation(
            session,
            account_id=account_id,
            target_type="user_service",
            target_id=int(order.id),
        )
        return _resolution(
            payment_id=None,
            order_id=int(order.id),
            operation=op,
            target_type="user_service",
            target_id=int(order.id),
        )

    return None


async def resolve_idempotency_key(
    session: AsyncSession,
    *,
    account_id: int,
    key: str,
) -> IdempotencyResolution:
    """Найти платёж/заказ/операцию по Idempotency-Key в рамках аккаунта."""
    ops = list(
        (
            await session.scalars(
                select(OperationModel)
                .where(
                    OperationModel.account_id == account_id,
                    OperationModel.idempotency_key == key,
                )
                .order_by(OperationModel.id.desc())
            )
        ).all()
    )
    if ops:
        targets = {(int(op.target_id or 0), op.target_type) for op in ops}
        if len(targets) > 1:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Idempotency-Key resolves to multiple operations",
            )
        return await _resolve_operation(session, account_id=account_id, op=ops[0])

    rows = list(
        (
            await session.scalars(
                select(IdempotencyKeyModel)
                .where(
                    IdempotencyKeyModel.account_id == account_id,
                    IdempotencyKeyModel.key == key,
                )
                .order_by(IdempotencyKeyModel.id.desc())
            )
        ).all()
    )
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "idempotency key not found")

    resolutions: list[IdempotencyResolution] = []
    for row in rows:
        resolved = await _resolve_idempotency_row(
            session, account_id=account_id, row=row
        )
        if resolved is not None:
            resolutions.append(resolved)

    if not resolutions:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "idempotency key not found")

    targets = {(r.target_type, r.target_id) for r in resolutions}
    if len(targets) > 1:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Idempotency-Key resolves to multiple targets",
        )
    return resolutions[0]


__all__ = ["resolve_idempotency_key"]
