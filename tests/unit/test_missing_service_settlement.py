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
async def test_service_settle_enqueues_async_delivery(monkeypatch):
    mngr, acc, session = _mngr("balance")
    usvc = SimpleNamespace(
        id=10,
        account_id=1,
        service_id=2,
        status="pending",
        error=None,
        private_data={},
    )
    service = SimpleNamespace(id=2)

    async def _get(model, pk, **kw):
        name = getattr(model, "__name__", "")
        if name == "UserServicesModel":
            return usvc
        if name == "ServiceModel":
            return service
        return None

    session.get = AsyncMock(side_effect=_get)
    monkeypatch.setattr("dependencies.payment.lock_account", AsyncMock(return_value=acc))
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    monkeypatch.setattr(
        "services.trigger_events.enqueue_trigger_event", AsyncMock()
    )
    op = SimpleNamespace(id=55)
    create_op = AsyncMock(return_value=(op, True))
    monkeypatch.setattr("dependencies.payment.create_operation", create_op)
    schedule = AsyncMock()
    monkeypatch.setattr("dependencies.payment.schedule_delivery", schedule)
    payment = _payment()
    payment.paid_at = None

    await mngr._settle(payment, {"paid": True})

    assert payment.status == PayStatus.PAID
    assert payment.paid_at is not None
    assert usvc.status == "pending"
    create_op.assert_awaited_once()
    assert create_op.await_args.kwargs["kind"] == "service.create"
    schedule.assert_awaited_once()
    assert schedule.await_args.kwargs["payload"]["operation_id"] == 55
    assert payment.private_data["fulfill_operation_id"] == 55
    session.commit.assert_awaited()


@pytest.mark.asyncio
async def test_resume_fulfillment_marks_paid_payment(monkeypatch):
    mngr, acc, session = _mngr("balance")
    usvc = SimpleNamespace(
        id=10,
        account_id=1,
        service_id=2,
        status="pending",
        error=None,
        private_data={},
        expires_at=None,
    )
    service = SimpleNamespace(id=2)
    payment = _payment()
    payment.status = PayStatus.PAID
    payment.private_data = {}

    async def _get(model, pk, **kw):
        name = getattr(model, "__name__", "")
        if name == "UserServicesModel":
            return usvc
        if name == "ServiceModel":
            return service
        return None

    session.get = AsyncMock(side_effect=_get)
    monkeypatch.setattr("dependencies.payment.lock_account", AsyncMock(return_value=acc))
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    monkeypatch.setattr(
        "services.trigger_events.enqueue_trigger_event", AsyncMock()
    )
    monkeypatch.setattr(
        "dependencies.payment.create_operation",
        AsyncMock(return_value=(SimpleNamespace(id=56), True)),
    )
    schedule = AsyncMock()
    monkeypatch.setattr("dependencies.payment.schedule_delivery", schedule)
    deliver = AsyncMock()
    monkeypatch.setattr("dependencies.payment.UserServicesMngr.deliver", deliver)

    await mngr._resume_fulfillment(payment)

    deliver.assert_not_awaited()
    schedule.assert_awaited_once()
    assert payment.private_data["fulfilled_payment_id"] == payment.id
    assert payment.private_data["fulfill_operation_id"] == 56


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
