"""Регрессия: provider-paid upgrade должен считаться до создания платежа."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.v1.user.purchases import create_purchase
from enums import PayStatus, PayTarget
from models.user_payments import UserPaymentsModel
from models.user_services import UserServicesModel
from schemas.payments import PaymentCreate

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_create_purchase_upgrade_passes_server_quote_to_provider(monkeypatch):
    usvc = UserServicesModel(
        id=11,
        account_id=1,
        service_id=2,
        status="active",
        price=Decimal("100.00"),
        discount=Decimal("0"),
        order_config={},
        private_data={},
    )
    service = SimpleNamespace(id=2, delivery="lua", is_active=True, settings={})
    payment = UserPaymentsModel(
        id=5,
        account_id=1,
        provider="testprov",
        amount=Decimal("25.00"),
        currency="RUB",
        status=PayStatus.PENDING,
        target=PayTarget.UPGRADE,
        user_svc_id=11,
        public_data={},
        private_data={},
        created_at=datetime.now(timezone.utc),
    )

    session = AsyncMock()
    session.scalar = AsyncMock(return_value=usvc)
    session.get = AsyncMock(return_value=service)
    session.commit = AsyncMock()

    pay_mngr = SimpleNamespace(
        s=session,
        create_pending=AsyncMock(return_value=payment),
    )
    svc_mngr = SimpleNamespace(s=session)
    promo_mngr = MagicMock()
    triggers = SimpleNamespace(fire=AsyncMock())
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                valkey=None,
                settings=SimpleNamespace(PUBLIC_URL="https://shop.example.test"),
            )
        )
    )
    body = PaymentCreate(provider="testprov", target="upgrade", user_svc_id=11)

    quote = SimpleNamespace(
        delta_price=Decimal("25.00"),
        new_price=Decimal("125.00"),
        resolved=SimpleNamespace(
            order_config={"tier": {"code": "pro"}},
            effective_settings={"cpu": 2},
        ),
    )
    monkeypatch.setattr(
        "api.v1.user.purchases.resolve_upgrade_quote",
        lambda *args, **kwargs: quote,
    )

    op = SimpleNamespace(id=77)
    create_operation = AsyncMock(return_value=(op, True))
    monkeypatch.setattr("api.v1.user.purchases.create_operation", create_operation)
    enqueue_op = AsyncMock()
    monkeypatch.setattr("api.v1.user.purchases.enqueue_operation_task", enqueue_op)
    monkeypatch.setattr("api.v1.user.purchases.publish_account_event", AsyncMock())
    monkeypatch.setattr("api.v1.user.purchases.enqueue_trigger_event", AsyncMock())
    monkeypatch.setattr(
        "api.v1.user.purchases.latest_operation_for_target", AsyncMock(return_value=None)
    )
    response = SimpleNamespace(headers={})

    result = await create_purchase(
        request=request,
        response=response,
        body=body,
        idempotency_key=None,
        acc=SimpleNamespace(id=1, login="u1"),
        pay_mngr=pay_mngr,
        svc_mngr=svc_mngr,
        usvc_mngr=MagicMock(),
        promo_mngr=promo_mngr,
        triggers=triggers,
    )

    assert result.id == 5
    assert result.operation_id == 77
    assert response.headers["Location"] == "/api/v1/user/purchases/5"
    pay_mngr.create_pending.assert_awaited_once()
    kwargs = pay_mngr.create_pending.await_args.kwargs
    assert pay_mngr.create_pending.await_args.args[1] == Decimal("25.00")
    assert kwargs["target"] == PayTarget.UPGRADE
    assert kwargs["user_svc_id"] == 11
    create_operation.assert_awaited_once()
    op_payload = create_operation.await_args.kwargs["request_payload"]
    assert op_payload["return_url"] == "https://shop.example.test/profile/services/11"
    enqueue_op.assert_awaited_once()
    assert payment.private_data["upgrade"]["new_price"] == "125.00"
    assert payment.private_data["upgrade"]["old_price"] == "100.00"
    assert payment.private_data["upgrade"]["old_config"] == {}
    assert payment.private_data["upgrade"]["new_config"] == {
        "tier": {"code": "pro"},
        "settings": {"cpu": 2},
    }
