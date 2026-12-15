from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.requests import Request

import api.v1.callback.payment as payment_module
from api.v1.callback.payment import _build_request, router

pytestmark = pytest.mark.unit


def test_payment_callback_route_accepts_get_and_post():
    callback_route = next(
        route for route in router.routes if route.path.endswith("/{provider}")
    )

    assert callback_route.methods is not None
    assert {"GET", "POST"} <= callback_route.methods


@pytest.mark.asyncio
async def test_build_request_maps_get_query_and_method():
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v1/callback/payment/demo",
        "raw_path": b"/api/v1/callback/payment/demo",
        "query_string": b"payment_id=42&success=true&sign=secret",
        "headers": [(b"host", b"example.test"), (b"x-provider", b"demo")],
        "client": ("203.0.113.10", 12345),
        "server": ("example.test", 80),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    data = await _build_request(Request(scope, receive))

    assert data.method == "GET"
    assert data.ip == "203.0.113.10"
    assert data.headers["x-provider"] == "demo"
    assert data.query == {"payment_id": "42", "success": "true", "sign": "secret"}
    assert data.body == {}


@pytest.mark.asyncio
async def test_commit_failure_releases_callback_dedup_key(monkeypatch):
    payment = SimpleNamespace(
        id=42,
        external_id="ext-1",
        status="paid",
        account_id=7,
        amount="40.00",
    )
    svc = SimpleNamespace(
        callback=AsyncMock(return_value=payment),
        s=SimpleNamespace(commit=AsyncMock(side_effect=RuntimeError("db down"))),
    )
    vk = AsyncMock()
    monkeypatch.setattr(
        payment_module, "_build_request", AsyncMock(return_value=SimpleNamespace())
    )
    monkeypatch.setattr(payment_module, "once", AsyncMock(return_value=True))
    monkeypatch.setattr(payment_module, "audit", AsyncMock())
    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.10"))

    with pytest.raises(RuntimeError, match="db down"):
        await payment_module.payment_callback("demo", request, svc, vk)

    vk.delete.assert_awaited_once_with("idem:pay:callback:demo:ext-1:paid")


@pytest.mark.asyncio
async def test_callback_runs_lua_without_db_lock_and_enqueues_failed_outbox(monkeypatch):
    from dependencies.payment import PayMngr
    from enums import PayStatus, PayTarget
    from models.user_payments import UserPaymentsModel

    order: list[str] = []
    session = AsyncMock()
    session.commit = AsyncMock(side_effect=lambda: order.append("commit"))
    payment = UserPaymentsModel(
        id=30,
        account_id=1,
        provider="demo",
        amount=Decimal("100.00"),
        currency="RUB",
        base_amount=Decimal("100.00"),
        status=PayStatus.PENDING,
        target=PayTarget.BALANCE,
        public_data={},
        private_data={},
    )
    mngr = PayMngr(session, bus=MagicMock(), box=MagicMock())
    mngr._provider = AsyncMock(
        return_value=SimpleNamespace(slug="demo", script_version=None)
    )
    mngr._script = AsyncMock(return_value=(SimpleNamespace(), "cb.lua", 1, None))
    mngr._secrets = MagicMock(return_value={})

    async def _run(*args, **kwargs):
        order.append("lua")
        return {"private": {"ok": True, "failed": True, "payment_id": 30}}

    mngr.runner.run_payment = _run
    mngr._locate = AsyncMock(return_value=payment)
    outbox = AsyncMock()
    monkeypatch.setattr("services.trigger_events.enqueue_trigger_event", outbox)
    req = SimpleNamespace(method="POST", ip="1.2.3.4", headers={}, query={}, body={})

    await mngr.callback("demo", req)

    assert order == ["commit", "lua"]
    assert payment.status == PayStatus.FAILED
    outbox.assert_awaited_once()
    assert outbox.await_args.args[1] == "payment.failed"


@pytest.mark.asyncio
async def test_callback_paid_balance_credits_once_and_enqueues_paid_outbox(monkeypatch):
    from dependencies.payment import PayMngr
    from enums import PayStatus, PayTarget
    from models.user_payments import UserPaymentsModel

    order: list[str] = []
    session = AsyncMock()
    session.commit = AsyncMock(side_effect=lambda: order.append("commit"))
    acc = SimpleNamespace(
        id=1,
        login="u1",
        balance=Decimal("0"),
        bonus_balance=Decimal("0"),
    )
    payment = UserPaymentsModel(
        id=31,
        account_id=1,
        provider="demo",
        amount=Decimal("100.00"),
        currency="RUB",
        base_amount=Decimal("100.00"),
        status=PayStatus.PENDING,
        target=PayTarget.BALANCE,
        public_data={},
        private_data={},
    )
    mngr = PayMngr(session, bus=MagicMock(), box=MagicMock())
    mngr._provider = AsyncMock(
        return_value=SimpleNamespace(slug="demo", script_version=None)
    )
    mngr._script = AsyncMock(return_value=(SimpleNamespace(), "cb.lua", 1, None))
    mngr._secrets = MagicMock(return_value={})
    mngr._credited_amount = AsyncMock(return_value=Decimal("100.00"))

    async def _run(*args, **kwargs):
        order.append("lua")
        return {"private": {"ok": True, "paid": True, "payment_id": 31}}

    mngr.runner.run_payment = _run
    mngr._locate = AsyncMock(return_value=payment)
    monkeypatch.setattr(
        "dependencies.payment.lock_account", AsyncMock(return_value=acc)
    )
    outbox = AsyncMock()
    monkeypatch.setattr("services.trigger_events.enqueue_trigger_event", outbox)
    req = SimpleNamespace(method="POST", ip="1.2.3.4", headers={}, query={}, body={})

    await mngr.callback("demo", req)

    assert order == ["commit", "lua"]
    assert payment.status == PayStatus.PAID
    assert acc.balance == Decimal("100.00")
    outbox.assert_awaited_once()
    assert outbox.await_args.args[1] == "payment.paid"
