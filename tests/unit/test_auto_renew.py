"""Unit tests for auto-renew accept split + scheduling."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from enums import Delivery, OperationKind, PriceType, UsvcStatus
from models.user_services import UserServicesMngr
from services.billing_executor import BillingExecutor
from utils.datetime_utils import utc_now

pytestmark = pytest.mark.unit


def _usvc():
    return SimpleNamespace(
        id=31,
        account_id=7,
        service_id=1,
        status=UsvcStatus.ACTIVE,
        auto_renew=True,
        auto_renew_attempts=1,
        auto_renew_last_error="insufficient_balance",
        price=Decimal("100.00"),
        duration=86400 * 30,
        expires_at=utc_now() + timedelta(hours=12),
        order_config={},
        pending_order_config=None,
    )


def _svc():
    return SimpleNamespace(
        id=1,
        price=Decimal("100.00"),
        duration=86400 * 30,
        price_type=PriceType.FIXED,
        pricing_config={},
        delivery=Delivery.KEY,
        is_active=True,
        settings={"allow_early_renew": True, "allow_auto_renew": True},
    )


class _FakeSession:
    def __init__(self, usvc, svc):
        self.usvc = usvc
        self.svc = svc
        self.added = []
        self.committed = 0

    async def get(self, model, pk, **kw):
        name = getattr(model, "__name__", "")
        if name == "UserServicesModel":
            return self.usvc
        if name == "ServiceModel":
            return self.svc
        return None

    async def scalar(self, stmt, *args, **kwargs):
        return None

    def add(self, obj):
        self.added.append(obj)
        if type(obj).__name__ == "OperationModel" and getattr(obj, "id", None) is None:
            obj.id = 100

    async def flush(self):
        pass

    async def commit(self):
        self.committed += 1


class _SM:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *args):
        return False


def _executor():
    cfg = SimpleNamespace(
        BILLING_CONCURRENCY=1,
        BILLING_QUEUE_KEY="billing:queue",
        BILLING_QUEUE_WINDOW=100,
        SETTINGS_CACHE_TTL=1,
        SECRETS_KEY=None,
    )
    return BillingExecutor(AsyncMock(), cfg)


@pytest.mark.asyncio
async def test_exec_svc_auto_renew_split_charges_and_enqueues_operation(monkeypatch):
    acc = SimpleNamespace(
        id=7, login="u7", balance=Decimal("250.00"), bonus_balance=Decimal("0.00")
    )
    monkeypatch.setattr(
        "services.billing_executor.lock_account", AsyncMock(return_value=acc)
    )
    usvc = _usvc()
    svc = _svc()
    session = _FakeSession(usvc, svc)
    executor = _executor()

    await executor.exec_svc_auto_renew_split(_SM(session), 31)

    assert acc.balance == Decimal("150.00")
    ops = [o for o in session.added if type(o).__name__ == "OperationModel"]
    assert len(ops) == 1
    assert ops[0].kind == OperationKind.SERVICE_AUTO_RENEW
    assert ops[0].target_id == 31
    assert ops[0].request_payload["source"] == "balance"
    assert ops[0].request_payload["charged_balance"] == "100.00"
    assert ops[0].request_payload["duration"] == 86400 * 30
    tasks = [t for t in session.added if type(t).__name__ == "ScheduledTaskModel"]
    assert any(
        t.task_kind == "operation" and t.payload.get("operation_id") == 100
        for t in tasks
    )
    assert session.committed == 1


@pytest.mark.asyncio
async def test_auto_renew_not_scheduled_without_early_renew(monkeypatch):
    scheduled = AsyncMock()
    monkeypatch.setattr("models.user_services.schedule_auto_renew", scheduled)
    usvc = SimpleNamespace(
        auto_renew=True,
        status=UsvcStatus.ACTIVE,
        expires_at=utc_now() + timedelta(days=1),
    )
    service = SimpleNamespace(
        settings={"allow_auto_renew": True, "allow_early_renew": False}
    )
    mngr = UserServicesMngr(AsyncMock(), AsyncMock())

    await mngr.schedule_auto_renew_if_enabled(usvc, service)

    scheduled.assert_not_awaited()


@pytest.mark.asyncio
async def test_exec_svc_auto_renew_split_insufficient_balance_enqueues_failure_event(
    monkeypatch,
):
    acc = SimpleNamespace(
        id=7, login="u7", balance=Decimal("10.00"), bonus_balance=Decimal("0.00")
    )
    monkeypatch.setattr(
        "services.billing_executor.lock_account", AsyncMock(return_value=acc)
    )
    monkeypatch.setattr("services.billing_executor.audit", AsyncMock())

    retries = []
    monkeypatch.setattr(
        "services.billing_executor.schedule_auto_renew",
        AsyncMock(side_effect=lambda s, uid, dt: retries.append((uid, dt))),
    )

    exp = datetime.now(timezone.utc) + timedelta(hours=20)
    usvc = _usvc()
    usvc.expires_at = exp
    usvc.auto_renew_attempts = 0
    usvc.auto_renew_last_error = None
    svc = _svc()
    session = _FakeSession(usvc, svc)
    executor = _executor()

    await executor.exec_svc_auto_renew_split(_SM(session), 31)

    assert usvc.status == UsvcStatus.ACTIVE
    assert usvc.auto_renew_last_error == "insufficient_balance"
    assert usvc.auto_renew_attempts == 1
    assert acc.balance == Decimal("10.00")
    assert len(retries) == 1
    assert retries[0][0] == 31
    assert retries[0][1] == exp - timedelta(hours=1)
    tasks = [t for t in session.added if type(t).__name__ == "ScheduledTaskModel"]
    assert any(
        t.task_kind == "trigger_event"
        and t.payload.get("event") == "service.auto_renew.failed"
        for t in tasks
    )
    assert not any(
        type(o).__name__ == "OperationModel" for o in session.added
    )
    assert session.committed == 1
