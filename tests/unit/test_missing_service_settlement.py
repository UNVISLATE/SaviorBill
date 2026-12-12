"""Settlement без услуги: balance по умолчанию, review/refund по настройке."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dependencies.payment import PayMngr
from enums import PayStatus, PayTarget

pytestmark = pytest.mark.unit


def _mngr(policy: str, fallback: str = "balance") -> tuple[PayMngr, SimpleNamespace, SimpleNamespace]:
    acc = SimpleNamespace(id=1, balance=Decimal("0"))
    session = AsyncMock()
    session.get = AsyncMock(return_value=None)

    async def _get(key: str, default: str | None = None) -> str:
        if key == "billing.settlement.missing_service_policy":
            return policy
        if key == "billing.settlement.refund_fallback":
            return fallback
        return default or ""

    mngr = PayMngr(
        session,
        bus=MagicMock(),
        box=MagicMock(),
        fx=SimpleNamespace(settings=SimpleNamespace(get=_get)),
    )
    mngr._credited_amount = AsyncMock(return_value=Decimal("100.00"))
    return mngr, acc, session


def _payment(target: str = PayTarget.SERVICE, user_svc_id: int | None = 999) -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        account_id=1,
        target=target,
        user_svc_id=user_svc_id,
        amount=Decimal("100.00"),
        base_amount=Decimal("100.00"),
        currency="RUB",
        status=PayStatus.PENDING,
        paid_at=None,
        external_id=None,
        private_data={},
    )


@pytest.mark.asyncio
async def test_missing_service_defaults_to_balance(monkeypatch):
    mngr, acc, _ = _mngr("balance")
    monkeypatch.setattr("dependencies.payment.lock_account", AsyncMock(return_value=acc))
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    payment = _payment()

    await mngr._settle(payment, {"paid": True})

    assert payment.status == PayStatus.PAID
    assert acc.balance == Decimal("100.00")
    assert payment.private_data["settlement_credit"]["reason"] == "service_not_found"


@pytest.mark.asyncio
async def test_missing_service_can_require_review(monkeypatch):
    mngr, acc, _ = _mngr("review")
    monkeypatch.setattr("dependencies.payment.lock_account", AsyncMock(return_value=acc))
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    payment = _payment()

    await mngr._settle(payment, {"paid": True})

    assert payment.status == PayStatus.REVIEW
    assert payment.paid_at is None
    assert acc.balance == Decimal("0")
    assert payment.private_data["review_reason"] == "service_missing"


@pytest.mark.asyncio
async def test_missing_service_refund_is_queued_for_review(monkeypatch):
    mngr, acc, _ = _mngr("refund", fallback="review")
    monkeypatch.setattr("dependencies.payment.lock_account", AsyncMock(return_value=acc))
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    payment = _payment()

    await mngr._settle(payment, {"paid": True})

    assert payment.status == PayStatus.REVIEW
    assert acc.balance == Decimal("0")
    assert payment.private_data["review_reason"] == "service_missing_refund_required"
    assert payment.private_data["refund_fallback"] == "review"


@pytest.mark.asyncio
async def test_fulfillment_error_keeps_payment_paid_and_sets_review(monkeypatch):
    mngr, acc, session = _mngr("balance")
    usvc = SimpleNamespace(
        id=10, service_id=2, status="pending", error=None, private_data={}
    )
    service = SimpleNamespace(id=2)
    session.get = AsyncMock(side_effect=[usvc, service, usvc])
    monkeypatch.setattr("dependencies.payment.lock_account", AsyncMock(return_value=acc))
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    schedule = AsyncMock()
    monkeypatch.setattr("dependencies.payment.schedule_delivery_retry", schedule)
    monkeypatch.setattr(
        "dependencies.payment.UserServicesMngr.deliver",
        AsyncMock(side_effect=RuntimeError("lua down")),
    )
    payment = _payment()
    payment.paid_at = None

    await mngr._settle(payment, {"paid": True})

    assert payment.status == PayStatus.REVIEW
    assert payment.paid_at is not None
    assert usvc.status == "failed"
    assert "lua down" in usvc.error
    schedule.assert_awaited_once()
    session.commit.assert_awaited()


@pytest.mark.asyncio
async def test_resume_fulfillment_marks_paid_payment(monkeypatch):
    mngr, acc, session = _mngr("balance")
    usvc = SimpleNamespace(
        id=10,
        service_id=2,
        status="pending",
        error=None,
        private_data={},
        expires_at=None,
    )
    service = SimpleNamespace(id=2)
    session.get = AsyncMock(side_effect=[usvc, service])
    monkeypatch.setattr("dependencies.payment.lock_account", AsyncMock(return_value=acc))
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    deliver = AsyncMock()
    monkeypatch.setattr("dependencies.payment.UserServicesMngr.deliver", deliver)
    payment = _payment()
    payment.status = PayStatus.PAID
    payment.private_data = {}

    await mngr._resume_fulfillment(payment)

    deliver.assert_awaited_once()
    assert payment.private_data["fulfilled_payment_id"] == payment.id


@pytest.mark.asyncio
async def test_missing_user_svc_id_for_service_does_not_credit_balance(monkeypatch):
    mngr, acc, _ = _mngr("balance")
    monkeypatch.setattr("dependencies.payment.lock_account", AsyncMock(return_value=acc))
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    payment = _payment(user_svc_id=None)

    await mngr._settle(payment, {"paid": True})

    assert payment.status == PayStatus.PAID
    assert acc.balance == Decimal("100.00")
    assert payment.private_data["settlement_credit"]["reason"] == "user_svc_id_missing"
