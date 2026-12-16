"""Разрешение Idempotency-Key текущего пользователя (/api/v1/user/idempotency)."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.auth import get_current_acc
from dependencies.db import get_db_session
from dependencies.rbac import require_perm
from dependencies.ratelimit import LimitKind, rate_limit
from models.user import UserModel
from schemas.idempotency import IdempotencyResolution
from services.idempotency_resolution import resolve_idempotency_key

router = APIRouter()

_IDEM_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{8,128}")


@router.get(
    "/idempotency/{key}",
    response_model=IdempotencyResolution,
    summary="Resolve Idempotency-Key",
    description=(
        "Resolves one of the current account's Idempotency-Key values into "
        "payment_id, order_id and operation_id. Used by profile deep links "
        "such as return_url templates with ?idem=<key>."
    ),
    dependencies=[
        Depends(require_perm("user.profile.read")),
        Depends(
            rate_limit("user.idempotency.resolve", LimitKind.DEFAULT, require_auth=True)
        ),
    ],
)
async def resolve_my_idempotency_key(
    key: str,
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> IdempotencyResolution:
    clean = key.strip()
    if not _IDEM_KEY_RE.fullmatch(clean):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Idempotency-Key must be 8-128 chars: letters, digits, . _ : -",
        )
    return await resolve_idempotency_key(session, account_id=int(acc.id), key=clean)


__all__ = ["router"]
