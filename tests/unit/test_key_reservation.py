"""Мягкая резервация цифровых ключей под pending-заказ."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from fastapi import HTTPException

from enums import Delivery
from lifecycle.delivery.provider.key_service import KeyService
from models.service_keys import ServiceKeysMngr
from models.user_services import UserServicesMngr
from utils.datetime_utils import utc_now

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_reserve_for_order_sets_soft_reservation():
    key = SimpleNamespace(
        id=1,
        reserved_order_id=None,
        reserved_until=None,
        is_used=False,
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=key), flush=AsyncMock())
    mngr = ServiceKeysMngr(session, box=MagicMock())

    ok = await mngr.reserve_for_order(5, 99, 600)

    assert ok is True
    assert key.reserved_order_id == 99
    assert key.reserved_until is not None
    assert key.reserved_until > utc_now() + timedelta(seconds=500)
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_key_issue_consumes_existing_reservation():
    key = SimpleNamespace(
        id=55,
        value="SECRET-KEY",
        is_used=False,
        order_id=None,
        used_at=None,
        reserved_order_id=7,
        reserved_until=utc_now() + timedelta(minutes=10),
    )
    session = AsyncMock()
    session.scalar = AsyncMock(return_value=key)
    usvc = SimpleNamespace(id=7, private_data={}, public_data={}, digikey_id=None)

    await KeyService(session).issue(usvc, SimpleNamespace(id=3), SimpleNamespace(id=1))

    assert key.is_used is True
    assert key.order_id == 7
    assert key.reserved_order_id is None
    assert key.reserved_until is None
    assert usvc.digikey_id == 55


@pytest.mark.asyncio
async def test_create_pending_key_order_reserves_when_ttl_mode(monkeypatch):
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    service = SimpleNamespace(
        id=3,
        price=Decimal("100.00"),
        price_type="fixed",
        pricing_config=None,
        duration=3600,
        params={},
        actions=[],
        settings={},
        delivery=Delivery.KEY,
    )
    resolved = SimpleNamespace(
        price=Decimal("100.00"),
        duration=3600,
        order_config={},
        effective_settings={},
    )
    monkeypatch.setattr(
        "models.user_services.resolve_service_order",
        lambda *args, **kwargs: resolved,
    )
    monkeypatch.setattr("models.user_services.lock_account", AsyncMock())
    reserve = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "models.service_keys.ServiceKeysMngr.reserve_for_order",
        reserve,
    )

    settings = SimpleNamespace(
        get=AsyncMock(return_value="ttl"),
        get_int=AsyncMock(return_value=600),
    )
    mngr = UserServicesMngr(
        session,
        bus=None,
        box=MagicMock(),
        settings=settings,
    )
    usvc = await mngr.create(
        SimpleNamespace(id=1),
        service,
        params={"steam_login": "player"},
        charge=False,
        deliver=False,
    )

    assert usvc.order_params == {"steam_login": "player"}
    reserve.assert_awaited_once_with(3, usvc.id, 600)


@pytest.mark.asyncio
async def test_delete_rejects_used_key():
    key = SimpleNamespace(id=1, is_used=True, order_id=10)
    session = SimpleNamespace(get=AsyncMock(return_value=key), delete=AsyncMock())
    mngr = ServiceKeysMngr(session, box=MagicMock())

    with pytest.raises(HTTPException) as exc:
        await mngr.delete(1)

    assert exc.value.status_code == 409
    session.delete.assert_not_awaited()
