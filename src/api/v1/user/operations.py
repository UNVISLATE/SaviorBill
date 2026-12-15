"""Асинхронные операции текущего пользователя (/api/v1/user/operations)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.auth import get_current_acc
from dependencies.db import get_db_session
from dependencies.rbac import require_perm
from models.operations import OperationModel
from models.user import UserModel
from schemas.operations import Operation

router = APIRouter()


@router.get(
    "/operations/{operation_id}",
    response_model=Operation,
    summary="Get async operation status",
    description=(
        "Returns one of the current account's asynchronous operations. "
        "Poll this endpoint (or listen to account SSE) until status is terminal."
    ),
    dependencies=[Depends(require_perm("user.profile.read"))],
)
async def get_my_operation(
    operation_id: int,
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> Operation:
    op = await session.get(OperationModel, operation_id)
    if op is None or op.account_id != acc.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "operation not found")
    return Operation.from_model(op)


__all__ = ["router"]
