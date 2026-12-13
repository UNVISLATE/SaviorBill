"""Refund для target=upgrade: откат конфига/цены и промокода."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.v1.admin.purchases import refund_payment
from dependencies.payment import PayMngr
from enums import PayStatus, PayTarget, UsvcStatus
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

    await mngr._apply_refund(payment, {"refunded": True})

    assert payment.status == PayStatus.REFUNDED
    assert acc.balance == Decimal("100.00")


@pytest.mark.asyncio
async def test_apply_refund_upgrade_reverts_config_and_promo(monkeypatch):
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
    apply_upgrade = AsyncMock()
    monkeypatch.setattr(
        "dependencies.payment.UserServicesMngr.apply_upgrade",
        apply_upgrade,
    )
    monkeypatch.setattr(
        "dependencies.payment.lock_account",
        AsyncMock(return_value=SimpleNamespace(id=1, balance=Decimal("0"))),
    )
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())

    await mngr._apply_refund(payment, {"refunded": True})

    assert payment.status == PayStatus.REFUNDED
    apply_upgrade.assert_awaited_once()
    assert apply_upgrade.await_args.kwargs["new_config"] == {"plan": "basic"}
    assert apply_upgrade.await_args.kwargs["new_price"] == Decimal("50.00")
    assert promo.used_count == 0
    session.delete.assert_awaited_once_with(promo_use)


@pytest.mark.asyncio
async def test_admin_refund_retries_refunding_without_new_claim():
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
    session.scalars = AsyncMock(return_value=[])
    svc = SimpleNamespace(
        claim_refund=AsyncMock(),
        refund=AsyncMock(return_value=payment),
    )

    result = await refund_payment(
        90,
        session=session,
        svc=svc,
        acc=SimpleNamespace(id=1),
        vk=AsyncMock(),
    )

    assert result.id == 90
    svc.claim_refund.assert_not_awaited()
    svc.refund.assert_awaited_once_with(payment, allow_review=True)


@pytest.mark.asyncio
async def test_admin_refund_rejected_does_not_mark_handled(monkeypatch):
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
    session = AsyncMock()
    session.get = AsyncMock(return_value=payment)
    session.commit = AsyncMock()
    svc = SimpleNamespace(
        claim_refund=AsyncMock(return_value=payment),
        refund=AsyncMock(return_value=payment),
    )
    marked: list[dict] = []

    class FakeTasksMngr:
        def __init__(self, *args, **kwargs):
            pass

        async def mark_handled(self, **kwargs):
            marked.append(kwargs)

    monkeypatch.setattr("api.v1.admin.purchases.AdminTasksMngr", FakeTasksMngr)

    result = await refund_payment(
        91,
        session=session,
        svc=svc,
        acc=SimpleNamespace(id=1),
        vk=AsyncMock(),
    )

    assert result.id == 91
    assert result.status == PayStatus.PAID
    assert marked == []
