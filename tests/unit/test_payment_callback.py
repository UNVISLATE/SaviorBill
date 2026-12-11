from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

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
        await payment_module.payment_callback(
            "demo", request, svc, SimpleNamespace(), vk
        )

    vk.delete.assert_awaited_once_with("idem:pay:callback:demo:ext-1:paid")
