"""Unit-тесты разрешения Idempotency-Key в связанные сущности."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.v1.user.idempotency import resolve_my_idempotency_key
from services.idempotency_resolution import resolve_idempotency_key

pytestmark = pytest.mark.unit


class _Result:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)


def _op(**kw):
    base = dict(
        id=42,
        account_id=5,
        kind="payment.create",
        target_type="payment",
        target_id=10,
        status="succeeded",
        idempotency_key="idem-key-12345",
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_resolve_operation_by_payment_returns_linked_order():
    op = _op()
    payment = SimpleNamespace(id=10, account_id=5, user_svc_id=77)
    session = AsyncMock()
    session.scalars = AsyncMock(return_value=_Result([op]))
    session.scalar = AsyncMock(return_value=payment)

    res = await resolve_idempotency_key(
        session, account_id=5, key="idem-key-12345"
    )

    assert res.payment_id == 10
    assert res.order_id == 77
    assert res.operation_id == 42
    assert res.target_type == "payment"
    assert res.target_id == 10
    assert res.status == "succeeded"
    session.scalars.assert_awaited_once()
    session.scalar.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_operation_by_service_returns_order_only():
    op = _op(
        id=43,
        kind="service.renew",
        target_type="user_service",
        target_id=88,
        status="processing",
    )
    order = SimpleNamespace(id=88, account_id=5)
    session = AsyncMock()
    session.scalars = AsyncMock(return_value=_Result([op]))
    session.scalar = AsyncMock(return_value=order)

    res = await resolve_idempotency_key(session, account_id=5, key="idem-key-12345")

    assert res.payment_id is None
    assert res.order_id == 88
    assert res.operation_id == 43
    assert res.target_type == "user_service"
    assert res.target_id == 88
    assert res.status == "processing"


@pytest.mark.asyncio
async def test_resolve_falls_back_to_idempotency_keys_and_latest_operation():
    row = SimpleNamespace(
        id=1,
        account_id=5,
        response_payment_id=10,
        response_order_id=None,
    )
    payment = SimpleNamespace(id=10, account_id=5, user_svc_id=77)
    latest_op = _op(id=44, target_type="payment", target_id=10, status="processing")
    session = AsyncMock()
    session.scalars = AsyncMock(
        side_effect=[_Result([]), _Result([row])]
    )
    session.scalar = AsyncMock(side_effect=[payment, latest_op])

    res = await resolve_idempotency_key(session, account_id=5, key="idem-key-12345")

    assert res.payment_id == 10
    assert res.order_id == 77
    assert res.operation_id == 44
    assert res.target_type == "payment"
    assert res.target_id == 10
    assert res.status == "processing"
    assert session.scalar.await_count == 2


@pytest.mark.asyncio
async def test_resolve_rejects_ambiguous_operations():
    ops = [
        _op(id=2, target_type="payment", target_id=20),
        _op(id=1, target_type="user_service", target_id=10),
    ]
    session = AsyncMock()
    session.scalars = AsyncMock(return_value=_Result(ops))

    with pytest.raises(HTTPException) as exc:
        await resolve_idempotency_key(session, account_id=5, key="idem-key-12345")

    assert exc.value.status_code == 409
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_unknown_key_returns_404():
    session = AsyncMock()
    session.scalars = AsyncMock(side_effect=[_Result([]), _Result([])])

    with pytest.raises(HTTPException) as exc:
        await resolve_idempotency_key(session, account_id=5, key="idem-key-12345")

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_endpoint_rejects_malformed_key_before_db_lookup():
    session = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await resolve_my_idempotency_key(
            key="short", acc=SimpleNamespace(id=5), session=session
        )

    assert exc.value.status_code == 400
    session.scalars.assert_not_awaited()
