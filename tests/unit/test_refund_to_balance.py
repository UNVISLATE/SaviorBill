"""Юнит-тест ручного возврата платежа на внутренний баланс."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from dependencies.payment import PayMngr
from enums import PayStatus, PayTarget
from models.user_payments import UserPaymentsModel

pytestmark = pytest.mark.unit


def _payment(*, user_svc_id: int | None = None) -> UserPaymentsModel:
    return UserPaymentsModel(
        id=1,
        account_id=1,
        provider="p",
        amount=Decimal("100"),
        base_amount=Decimal("100"),
        currency="RUB",
        target=PayTarget.SERVICE,
        user_svc_id=user_svc_id,
        status=PayStatus.REVIEW,
        public_data={},
        private_data={},
    )


@pytest.mark.asyncio
async def test_refund_to_balance_credits_account(monkeypatch):
    payment = _payment()
    acc = SimpleNamespace(id=1, balance=Decimal("0"))
    session = AsyncMock()
    session.get = AsyncMock(return_value=payment)
    monkeypatch.setattr(
        "dependencies.payment.lock_account", AsyncMock(return_value=acc)
    )
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    mngr = PayMngr(session, bus=MagicMock(), box=MagicMock())

    result = await mngr.refund_to_balance(1, actor_id=7)

    assert result.status == PayStatus.REFUNDED
    assert acc.balance == Decimal("100")
    assert payment.private_data["refund"]["manual"] == "balance"


@pytest.mark.asyncio
async def test_refund_to_balance_rejects_active_service(monkeypatch):
    payment = _payment(user_svc_id=10)
    usvc = SimpleNamespace(id=10, status="active", account_id=1)
    session = AsyncMock()
    session.get = AsyncMock(side_effect=[payment, usvc])
    mngr = PayMngr(session, bus=MagicMock(), box=MagicMock())

    with pytest.raises(HTTPException) as exc:
        await mngr.refund_to_balance(1, actor_id=7)
    assert exc.value.status_code == 409
