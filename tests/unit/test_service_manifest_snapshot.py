"""Юнит-тесты снимка manifest и блокировки выдачи от refund."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dependencies.payment import PayMngr
from enums import PayStatus, PayTarget
from models.service import ServiceMngr
from models.user_payments import UserPaymentsModel

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_manifest_snapshot_replaces_on_script_version_change():
    script = SimpleNamespace(settings={"manifest": {"name": "new"}})
    session = SimpleNamespace(get=AsyncMock(return_value=script))
    mngr = ServiceMngr(session)

    out = await mngr._snapshot_manifest(
        "lua", 5, {"manifest": {"name": "old"}, "x": 1}, replace=True
    )

    assert out == {"manifest": {"name": "new"}, "x": 1}


@pytest.mark.asyncio
async def test_manifest_snapshot_removes_stale_when_script_has_none():
    session = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(settings={}))
    )
    mngr = ServiceMngr(session)

    out = await mngr._snapshot_manifest(
        "lua", 5, {"manifest": {"name": "old"}}, replace=True
    )

    assert out == {}


@pytest.mark.asyncio
async def test_fulfill_skips_when_payment_left_paid():
    payment = UserPaymentsModel(
        id=1,
        account_id=1,
        provider="p",
        amount=Decimal("10"),
        currency="RUB",
        target=PayTarget.SERVICE,
        user_svc_id=2,
        status=PayStatus.REFUNDING,
        public_data={},
        private_data={},
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=payment),
        scalar=AsyncMock(),
        add=AsyncMock(),
    )
    mngr = PayMngr(session, bus=None, box=None)

    await mngr._fulfill(payment, None, Decimal("10"))

    session.get.assert_awaited_once_with(
        UserPaymentsModel, 1, populate_existing=True, with_for_update=True
    )
    session.scalar.assert_not_awaited()
