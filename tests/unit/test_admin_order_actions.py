"""Юнит-тесты админских действий над выданной услугой."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.v1.admin.orders import (
    OrderAdminAction,
    admin_order_action,
    admin_order_retry,
)
from models.user_services import UserServicesModel
from utils.datetime_utils import utc_now

pytestmark = pytest.mark.unit


def _usvc(status: str) -> UserServicesModel:
    return UserServicesModel(
        id=10,
        account_id=1,
        service_id=2,
        status=status,
        price=Decimal("10.00"),
        discount=Decimal("0"),
        order_config={},
        auto_renew=False,
        created_at=utc_now(),
        public_data={},
        private_data={},
    )


def _args(usvc):
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=usvc),
        get=AsyncMock(return_value=SimpleNamespace(id=1)),
        commit=AsyncMock(),
    )
    svc_mngr = SimpleNamespace(by_id=AsyncMock(return_value=SimpleNamespace(id=2)))
    usvc_mngr = SimpleNamespace(
        run_action=AsyncMock(),
        deliver=AsyncMock(),
    )
    request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    return session, svc_mngr, usvc_mngr, request


@pytest.mark.asyncio
async def test_admin_order_action_runs_lifecycle(monkeypatch):
    usvc = _usvc("active")
    session, svc_mngr, usvc_mngr, request = _args(usvc)
    monkeypatch.setattr("api.v1.admin.orders.audit", AsyncMock())

    await admin_order_action(
        10, OrderAdminAction(action="stop"), request, session, svc_mngr, usvc_mngr
    )

    usvc_mngr.run_action.assert_awaited_once()
    assert usvc_mngr.run_action.await_args.args[-1] == "stop"
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_order_retry_failed_reruns_delivery(monkeypatch):
    usvc = _usvc("failed")
    session, svc_mngr, usvc_mngr, request = _args(usvc)
    monkeypatch.setattr("api.v1.admin.orders.audit", AsyncMock())

    await admin_order_retry(10, request, session, svc_mngr, usvc_mngr)

    usvc_mngr.deliver.assert_awaited_once()
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_order_retry_provisioning_schedules_poll(monkeypatch):
    usvc = _usvc("provisioning")
    session, svc_mngr, usvc_mngr, request = _args(usvc)
    schedule = AsyncMock()
    monkeypatch.setattr("api.v1.admin.orders.audit", AsyncMock())
    monkeypatch.setattr("api.v1.admin.orders.schedule_provision_poll", schedule)

    await admin_order_retry(10, request, session, svc_mngr, usvc_mngr)

    schedule.assert_awaited_once()
    usvc_mngr.deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_order_retry_rejects_active():
    usvc = _usvc("active")
    session, svc_mngr, usvc_mngr, request = _args(usvc)

    with pytest.raises(HTTPException) as exc:
        await admin_order_retry(10, request, session, svc_mngr, usvc_mngr)
    assert exc.value.status_code == 409
