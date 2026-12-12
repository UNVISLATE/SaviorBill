"""Юнит-тесты резерва промокодов под неоплаченные заказы."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from models.promo_codes import PromoCodesMngr
from models.promo_reservation import PromoReservationsModel
from utils.datetime_utils import utc_now

pytestmark = pytest.mark.unit


def _reservation(order_id: int = 10, *, minutes: int = 30) -> SimpleNamespace:
    return SimpleNamespace(
        id=3,
        promocode_id=7,
        account_id=42,
        order_id=order_id,
        expires_at=utc_now() + timedelta(minutes=minutes),
    )


def test_reservation_schema_is_scoped_to_code_account_and_order():
    cols = PromoReservationsModel.__table__.columns
    assert {"promocode_id", "account_id", "order_id", "expires_at"} <= set(cols.keys())
    assert cols["order_id"].nullable is False
    assert cols["expires_at"].nullable is False
    constraints = {
        c.name for c in PromoReservationsModel.__table__.constraints if c.name
    }
    assert "uq_promo_reservations_code_account" in constraints


@pytest.mark.asyncio
async def test_record_use_turns_reservation_into_use_without_double_count(monkeypatch):
    promo = SimpleNamespace(id=7, used_count=1)
    acc = SimpleNamespace(id=42)
    reservation = _reservation()
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=reservation),
        delete=AsyncMock(),
        add=MagicMock(),
        flush=AsyncMock(),
    )
    cancel = AsyncMock()
    monkeypatch.setattr(
        "services.scheduler_outbox.cancel_promo_reservation_expire", cancel
    )

    await PromoCodesMngr(session).record_use(promo, acc, order_id=10)

    assert promo.used_count == 1
    session.delete.assert_awaited_once_with(reservation)
    cancel.assert_awaited_once_with(session, reservation.id)
    added = session.add.call_args.args[0]
    assert added.order_id == 10


@pytest.mark.asyncio
async def test_refund_rollback_releases_use_and_reservation_once_each(monkeypatch):
    from dependencies.payment import PayMngr

    promo = SimpleNamespace(id=7, used_count=2)
    use = SimpleNamespace(id=4)
    reservation = _reservation()
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[promo, reservation, use]),
        delete=AsyncMock(),
        execute=AsyncMock(),
    )
    cancel = AsyncMock()
    monkeypatch.setattr(
        "dependencies.payment.cancel_promo_reservation_expire", cancel
    )
    monkeypatch.setattr("dependencies.payment.audit", AsyncMock())
    mngr = PayMngr(session, bus=MagicMock(), box=MagicMock())
    payment = SimpleNamespace(id=1, private_data={})
    usvc = SimpleNamespace(id=10, private_data={})

    await mngr._rollback_promo(payment, usvc, promo_id=7)

    assert promo.used_count == 0
    assert session.delete.await_count == 2
    cancel.assert_awaited_once_with(session, reservation.id)


@pytest.mark.asyncio
async def test_purge_expired_releases_quota_for_other_codes(monkeypatch):
    promo = SimpleNamespace(id=7, used_count=1)
    expired = _reservation(order_id=9, minutes=-1)
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[expired]),
        delete=AsyncMock(),
        execute=AsyncMock(),
    )
    cancel = AsyncMock()
    monkeypatch.setattr(
        "services.scheduler_outbox.cancel_promo_reservation_expire", cancel
    )

    await PromoCodesMngr(session)._purge_expired(promo)

    assert promo.used_count == 0
    session.delete.assert_awaited_once_with(expired)


@pytest.mark.asyncio
async def test_reserve_creates_row_and_holds_quota(monkeypatch):
    promo = SimpleNamespace(id=7, used_count=0, max_uses=5)
    acc = SimpleNamespace(id=42)
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[1, None]),
        add=MagicMock(),
        flush=AsyncMock(),
    )
    schedule = AsyncMock()
    monkeypatch.setattr(
        "services.scheduler_outbox.schedule_promo_reservation_expire", schedule
    )

    row = await PromoCodesMngr(session).reserve(promo, acc, 10, ttl_sec=600)

    assert promo.used_count == 1
    assert row.promocode_id == 7
    assert row.order_id == 10
    session.add.assert_called_once_with(row)
    schedule.assert_awaited_once_with(session, row.id, row.expires_at)


@pytest.mark.asyncio
async def test_reserve_same_order_extends_ttl_without_new_quota(monkeypatch):
    promo = SimpleNamespace(id=7, used_count=1, max_uses=5)
    acc = SimpleNamespace(id=42)
    reservation = _reservation(order_id=10)
    old_expires = reservation.expires_at
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[1, reservation]),
        add=MagicMock(),
        flush=AsyncMock(),
    )
    schedule = AsyncMock()
    monkeypatch.setattr(
        "services.scheduler_outbox.schedule_promo_reservation_expire", schedule
    )

    row = await PromoCodesMngr(session).reserve(promo, acc, 10, ttl_sec=600)

    assert row is reservation
    assert promo.used_count == 1
    assert row.expires_at >= old_expires
    schedule.assert_awaited_once_with(session, reservation.id, reservation.expires_at)
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_reserve_other_order_conflicts(monkeypatch):
    promo = SimpleNamespace(id=7, used_count=1, max_uses=5)
    acc = SimpleNamespace(id=42)
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[1, _reservation(order_id=10)]),
        add=MagicMock(),
        flush=AsyncMock(),
    )
    monkeypatch.setattr(
        "services.scheduler_outbox.schedule_promo_reservation_expire", AsyncMock()
    )

    with pytest.raises(HTTPException) as exc:
        await PromoCodesMngr(session).reserve(promo, acc, 11, ttl_sec=600)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_expired_reservation_is_released_before_new_one(monkeypatch):
    promo = SimpleNamespace(id=7, used_count=1, max_uses=5)
    acc = SimpleNamespace(id=42)
    expired = _reservation(order_id=9, minutes=-1)
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[1, expired, None]),
        delete=AsyncMock(),
        add=MagicMock(),
        flush=AsyncMock(),
    )
    monkeypatch.setattr(
        "services.scheduler_outbox.schedule_promo_reservation_expire", AsyncMock()
    )
    cancel = AsyncMock()
    monkeypatch.setattr(
        "services.scheduler_outbox.cancel_promo_reservation_expire", cancel
    )

    row = await PromoCodesMngr(session).reserve(promo, acc, 10, ttl_sec=600)

    session.delete.assert_awaited_once_with(expired)
    cancel.assert_awaited_once_with(session, expired.id)
    assert promo.used_count == 1
    assert row.order_id == 10
