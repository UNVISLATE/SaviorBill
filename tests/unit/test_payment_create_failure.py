"""Ошибка create у провайдера не должна оставлять pending-заказ."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from api.v1.user.purchases import create_purchase
from dependencies.payment import PayMngr
from enums import PayTarget
from schemas.payments import PaymentCreate

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_pay_mngr_create_raises_on_provider_error(monkeypatch):
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    mngr = PayMngr(
        session,
        bus=MagicMock(),
        box=MagicMock(),
        fx=SimpleNamespace(base_currency=AsyncMock(return_value="RUB")),
    )
    provider = SimpleNamespace(
        slug="testprov",
        currency="RUB",
        currencies=[],
        fee_enabled=False,
        script_version=1,
        script_id=1,
    )
    mngr._provider = AsyncMock(return_value=provider)
    mngr._script = AsyncMock(return_value=(SimpleNamespace(), "pay.lua", 1, None))
    mngr._secrets = MagicMock(return_value={})
    mngr.runner.run_payment = AsyncMock(side_effect=RuntimeError("provider down"))
    schedule = AsyncMock()
    monkeypatch.setattr("dependencies.payment.schedule_payment_recheck", schedule)

    with pytest.raises(HTTPException) as exc:
        await mngr.create(SimpleNamespace(id=1), Decimal("10.00"), "testprov")

    assert exc.value.status_code == 502
    schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_pay_mngr_create_rejects_missing_payment_url(monkeypatch):
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    mngr = PayMngr(
        session,
        bus=MagicMock(),
        box=MagicMock(),
        fx=SimpleNamespace(base_currency=AsyncMock(return_value="RUB")),
    )
    provider = SimpleNamespace(
        slug="testprov",
        currency="RUB",
        currencies=[],
        fee_enabled=False,
        script_version=1,
        script_id=1,
    )
    mngr._provider = AsyncMock(return_value=provider)
    mngr._script = AsyncMock(return_value=(SimpleNamespace(), "pay.lua", 1, None))
    mngr._secrets = MagicMock(return_value={})
    mngr.runner.run_payment = AsyncMock(
        return_value={"public": {}, "private": {"external_id": "ext-1"}}
    )

    with pytest.raises(HTTPException) as exc:
        await mngr.create(SimpleNamespace(id=1), Decimal("10.00"), "testprov")

    assert exc.value.status_code == 502
    payment = session.add.call_args.args[0]
    assert payment.status == "failed"
    assert "payment URL" in payment.private_data["error"]


@pytest.mark.asyncio
async def test_create_purchase_does_not_commit_on_provider_error(monkeypatch):
    service = SimpleNamespace(
        id=1,
        name="VPN",
        price=Decimal("100.00"),
        settings={},
        delivery="key",
        duration=3600,
    )
    resolved = SimpleNamespace(
        price=Decimal("100.00"),
        duration=3600,
        order_config={"tier": {"code": "base"}},
        effective_settings={},
    )
    usvc = SimpleNamespace(id=11, private_data={})
    session = AsyncMock()
    session.commit = AsyncMock()
    session.execute = AsyncMock(
        return_value=SimpleNamespace(all=MagicMock(return_value=[]))
    )
    pay_mngr = SimpleNamespace(
        s=session,
        create=AsyncMock(side_effect=HTTPException(502, "provider down")),
    )
    svc_mngr = SimpleNamespace(
        get_active=AsyncMock(return_value=service),
        s=session,
    )
    usvc_mngr = SimpleNamespace(create=AsyncMock(return_value=usvc))
    triggers = SimpleNamespace(fire=AsyncMock())
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                settings=SimpleNamespace(PUBLIC_URL="https://shop.example.test")
            )
        )
    )
    monkeypatch.setattr(
        "api.v1.user.purchases.resolve_service_order",
        lambda *args, **kwargs: resolved,
    )
    monkeypatch.setattr(
        "api.v1.user.purchases.apply_discount_with_floor",
        lambda *args, **kwargs: Decimal("100.00"),
    )

    body = PaymentCreate(provider="testprov", target="service", service_id=1)
    with pytest.raises(HTTPException):
        await create_purchase(
            request=request,
            body=body,
            acc=SimpleNamespace(id=1),
            pay_mngr=pay_mngr,
            svc_mngr=svc_mngr,
            usvc_mngr=usvc_mngr,
            promo_mngr=MagicMock(),
            triggers=triggers,
        )

    session.commit.assert_not_awaited()
    triggers.fire.assert_not_awaited()
