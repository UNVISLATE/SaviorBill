"""Refund for target=upgrade: async operation + refund revert flow."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.v1.admin.purchases import refund_payment
from dependencies.payment import PayMngr
from enums import OperationKind, PayStatus, PayTarget, UsvcStatus
from models.service import ServiceModel
from models.user_payments import UserPaymentsModel
from models.user_services import UserServicesModel

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_apply_refund_missing_service_does_not_touch_balance(monkeypatch):
    payment = UserPaymentsModel(
        id=89,
        account_id=1,
        provider="testprov",
        amount=Decimal("100.00"),
        base_amount=Decimal("100.00"),
        currency="RUB",
        target=PayTarget.SERVICE,
        user_svc_id=999,
        status=PayStatus.PAID,
        private_data={},
    )
    acc = SimpleNamespace(id=1, balance=Decimal("100.00"))
    session = AsyncMock()
    session.scalar = AsyncMock(return_value=None)
    session.flush = AsyncMock()
    mngr = PayMngr(session, bus=MagicMock(), box=MagicMock())
    monkeypatch.setattr(
        "dependencies.payment.lock_account", AsyncMock(return_value=acc)
    )
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    monkeypatch.setattr(
        "services.trigger_events.enqueue_trigger_event", AsyncMock()
    )

    await mngr._apply_refund(payment, {"refunded": True})

    assert payment.status == PayStatus.REFUNDED
    assert acc.balance == Decimal("100.00")


@pytest.mark.asyncio
async def test_apply_refund_upgrade_enqueues_revert_operation_and_promo(monkeypatch):
    payment = UserPaymentsModel(
        id=88,
        account_id=1,
        provider="testprov",
        amount=Decimal("25.00"),
        base_amount=Decimal("25.00"),
        currency="RUB",
        target=PayTarget.UPGRADE,
        user_svc_id=10,
        status=PayStatus.PAID,
        private_data={
            "upgrade": {
                "old_config": {"plan": "basic"},
                "old_price": "50.00",
                "promocode_id": 7,
            }
        },
    )
    usvc = UserServicesModel(
        id=10,
        account_id=1,
        service_id=2,
        status=UsvcStatus.ACTIVE,
        price=Decimal("100.00"),
        order_config={"plan": "pro"},
        private_data={},
    )
    promo = SimpleNamespace(id=7, used_count=1)
    promo_use = SimpleNamespace(id=3)

    session = AsyncMock()
    session.scalar = AsyncMock(side_effect=[usvc, promo, None, promo_use])
    session.get = AsyncMock(return_value=ServiceModel(id=2, delivery="key"))
    session.delete = AsyncMock()
    session.flush = AsyncMock()

    mngr = PayMngr(session, bus=MagicMock(), box=MagicMock())
    op = SimpleNamespace(id=5)
    create_op = AsyncMock(return_value=(op, True))
    enqueue_op = AsyncMock()
    monkeypatch.setattr("dependencies.payment.create_operation", create_op)
    monkeypatch.setattr("dependencies.payment.enqueue_operation_task", enqueue_op)
    monkeypatch.setattr(
        "services.trigger_events.enqueue_trigger_event", AsyncMock()
    )
    monkeypatch.setattr(
        "dependencies.payment.lock_account",
        AsyncMock(return_value=SimpleNamespace(id=1, balance=Decimal("0"))),
    )
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())

    await mngr._apply_refund(payment, {"refunded": True})

    assert payment.status == PayStatus.REFUNDED
    create_op.assert_awaited_once()
    kwargs = create_op.await_args.kwargs
    assert kwargs["kind"] == OperationKind.SERVICE_UPGRADE
    assert kwargs["target_id"] == 10
    assert kwargs["request_payload"]["source"] == "refund"
    assert kwargs["request_payload"]["new_config"] == {"plan": "basic"}
    assert kwargs["request_payload"]["new_price"] == "50.00"
    enqueue_op.assert_awaited_once()
    assert promo.used_count == 0
    session.delete.assert_awaited_once_with(promo_use)


@pytest.mark.asyncio
async def test_admin_refund_retries_refunding_without_new_claim(monkeypatch):
    from datetime import datetime, timezone

    payment = UserPaymentsModel(
        id=90,
        account_id=1,
        provider="testprov",
        amount=Decimal("100.00"),
        currency="RUB",
        target=PayTarget.SERVICE,
        user_svc_id=10,
        status=PayStatus.REFUNDING,
        public_data={},
        private_data={},
        created_at=datetime.now(timezone.utc),
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=payment)
    session.commit = AsyncMock()
    svc = SimpleNamespace(claim_refund=AsyncMock())
    op = SimpleNamespace(id=12, kind=OperationKind.PAYMENT_REFUND)
    create_op = AsyncMock(return_value=(op, True))
    enqueue_op = AsyncMock()
    publish_op = AsyncMock()
    monkeypatch.setattr("api.v1.admin.purchases.create_operation", create_op)
    monkeypatch.setattr("api.v1.admin.purchases.enqueue_operation_task", enqueue_op)
    monkeypatch.setattr("api.v1.admin.purchases.publish_operation_updated", publish_op)
    monkeypatch.setattr(
        "api.v1.admin.purchases.OperationAdmin.from_model",
        lambda m: SimpleNamespace(id=m.id, kind=m.kind),
    )
    response = SimpleNamespace(headers={})

    result = await refund_payment(
        90,
        response=response,
        session=session,
        svc=svc,
        acc=SimpleNamespace(id=1),
        vk=AsyncMock(),
    )

    assert result.id == 12
    assert result.kind == OperationKind.PAYMENT_REFUND
    assert response.headers["Location"] == "/api/v1/admin/operations/jobs/12"
    svc.claim_refund.assert_not_awaited()
    create_op.assert_awaited_once()
    assert create_op.await_args.kwargs["kind"] == OperationKind.PAYMENT_REFUND
    assert create_op.await_args.kwargs["target_id"] == 90
    enqueue_op.assert_awaited_once()
    assert enqueue_op.await_args.kwargs["payload"] == {"payment_id": 90}
    session.commit.assert_awaited_once()
    publish_op.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_refund_claims_paid_payment_and_enqueues_operation(monkeypatch):
    from datetime import datetime, timezone

    payment = UserPaymentsModel(
        id=91,
        account_id=1,
        provider="testprov",
        amount=Decimal("100.00"),
        currency="RUB",
        target=PayTarget.SERVICE,
        user_svc_id=10,
        status=PayStatus.PAID,
        public_data={},
        private_data={},
        created_at=datetime.now(timezone.utc),
    )
    claimed = UserPaymentsModel(
        id=91,
        account_id=1,
        provider="testprov",
        amount=Decimal("100.00"),
        currency="RUB",
        target=PayTarget.SERVICE,
        user_svc_id=10,
        status=PayStatus.REFUNDING,
        public_data={},
        private_data={},
        created_at=datetime.now(timezone.utc),
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=payment)
    session.commit = AsyncMock()
    svc = SimpleNamespace(claim_refund=AsyncMock(return_value=claimed))
    op = SimpleNamespace(id=13, kind=OperationKind.PAYMENT_REFUND)
    create_op = AsyncMock(return_value=(op, True))
    enqueue_op = AsyncMock()
    monkeypatch.setattr("api.v1.admin.purchases.create_operation", create_op)
    monkeypatch.setattr("api.v1.admin.purchases.enqueue_operation_task", enqueue_op)
    monkeypatch.setattr(
        "api.v1.admin.purchases.publish_operation_updated", AsyncMock()
    )
    monkeypatch.setattr(
        "api.v1.admin.purchases.OperationAdmin.from_model",
        lambda m: SimpleNamespace(id=m.id, kind=m.kind),
    )

    result = await refund_payment(
        91,
        response=SimpleNamespace(headers={}),
        session=session,
        svc=svc,
        acc=SimpleNamespace(id=7),
        vk=AsyncMock(),
    )

    assert result.id == 13
    svc.claim_refund.assert_awaited_once_with(91, allow_review=True)
    assert create_op.await_args.kwargs["actor_id"] == 7
    assert create_op.await_args.kwargs["account_id"] == 1
    enqueue_op.assert_awaited_once()
    session.commit.assert_awaited_once()
