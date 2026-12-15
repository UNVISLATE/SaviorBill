"""Unit tests for admin order async action/retry endpoints (202 + operation)."""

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
from enums import OperationKind, UsvcStatus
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


def _args(usvc, monkeypatch, *, delivery: str = "lua"):
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=usvc),
        get=AsyncMock(return_value=SimpleNamespace(id=1)),
        commit=AsyncMock(),
    )
    svc_mngr = SimpleNamespace(
        by_id=AsyncMock(return_value=SimpleNamespace(id=2, delivery=delivery))
    )
    request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        app=SimpleNamespace(state=SimpleNamespace(valkey=None)),
    )
    response = SimpleNamespace(headers={})
    caller = SimpleNamespace(id=7)
    op = SimpleNamespace(id=101, kind="", status="pending")
    create_op = AsyncMock(return_value=(op, True))
    enqueue_op = AsyncMock()
    publish_op = AsyncMock()
    monkeypatch.setattr("api.v1.admin.orders.audit", AsyncMock())
    monkeypatch.setattr("api.v1.admin.orders.create_operation", create_op)
    monkeypatch.setattr("api.v1.admin.orders.enqueue_operation_task", enqueue_op)
    monkeypatch.setattr(
        "api.v1.admin.orders.publish_operation_updated", publish_op
    )
    monkeypatch.setattr(
        "api.v1.admin.orders.OperationAdmin.from_model",
        lambda m: SimpleNamespace(
            id=m.id, kind=m.kind, status=getattr(m, "status", "pending")
        ),
    )
    return (
        session,
        svc_mngr,
        request,
        response,
        caller,
        op,
        create_op,
        enqueue_op,
        publish_op,
    )


@pytest.mark.asyncio
async def test_admin_order_action_enqueues_operation(monkeypatch):
    usvc = _usvc("active")
    (
        session,
        svc_mngr,
        request,
        response,
        caller,
        op,
        create_op,
        enqueue_op,
        publish_op,
    ) = _args(usvc, monkeypatch)

    result = await admin_order_action(
        10,
        OrderAdminAction(action="stop"),
        request,
        response,
        session,
        svc_mngr,
        caller,
    )

    assert result.id == 101
    assert response.headers["Location"] == "/api/v1/admin/operations/jobs/101"
    create_op.assert_awaited_once()
    kwargs = create_op.await_args.kwargs
    assert kwargs["kind"] == OperationKind.SERVICE_ACTION
    assert kwargs["account_id"] == 1
    assert kwargs["actor_id"] == 7
    assert kwargs["target_id"] == 10
    assert kwargs["request_payload"]["action"] == "stop"
    assert kwargs["request_payload"]["via"] == "admin"
    enqueue_op.assert_awaited_once_with(
        session, op, payload={"user_svc_id": 10}
    )
    session.commit.assert_awaited_once()
    publish_op.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_order_action_rejects_key_service(monkeypatch):
    usvc = _usvc("active")
    session, svc_mngr, request, response, caller, *_ = _args(
        usvc, monkeypatch, delivery="key"
    )

    with pytest.raises(HTTPException) as exc:
        await admin_order_action(
            10,
            OrderAdminAction(action="stop"),
            request,
            response,
            session,
            svc_mngr,
            caller,
        )
    assert exc.value.status_code == 400
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_order_retry_failed_enqueues_operation(monkeypatch):
    usvc = _usvc("failed")
    (
        session,
        svc_mngr,
        request,
        response,
        caller,
        op,
        create_op,
        enqueue_op,
        publish_op,
    ) = _args(usvc, monkeypatch)

    result = await admin_order_retry(
        10, request, response, session, svc_mngr, caller
    )

    assert result.id == 101
    assert response.headers["Location"] == "/api/v1/admin/operations/jobs/101"
    kwargs = create_op.await_args.kwargs
    assert kwargs["kind"] == OperationKind.SERVICE_RETRY
    assert kwargs["request_payload"]["source_status"] == "failed"
    enqueue_op.assert_awaited_once()
    session.commit.assert_awaited_once()
    publish_op.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_order_retry_provisioning_enqueues_operation(monkeypatch):
    usvc = _usvc("provisioning")
    (
        session,
        svc_mngr,
        request,
        response,
        caller,
        op,
        create_op,
        enqueue_op,
        publish_op,
    ) = _args(usvc, monkeypatch)

    await admin_order_retry(10, request, response, session, svc_mngr, caller)

    kwargs = create_op.await_args.kwargs
    assert kwargs["kind"] == OperationKind.SERVICE_RETRY
    assert kwargs["request_payload"]["source_status"] == UsvcStatus.PROVISIONING
    enqueue_op.assert_awaited_once()
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_order_retry_rejects_active(monkeypatch):
    usvc = _usvc("active")
    session, svc_mngr, request, response, caller, op, create_op, *_ = _args(
        usvc, monkeypatch
    )

    with pytest.raises(HTTPException) as exc:
        await admin_order_retry(
            10, request, response, session, svc_mngr, caller
        )
    assert exc.value.status_code == 409
    create_op.assert_not_awaited()
