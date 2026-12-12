"""Политика компенсации после исчерпания retry выдачи."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.billing_executor import BillingExecutor

pytestmark = pytest.mark.unit


def _executor(policy: str) -> BillingExecutor:
    executor = BillingExecutor(vk=MagicMock(), cfg=MagicMock())
    executor._settings_mngr = lambda session: SimpleNamespace(
        get=AsyncMock(return_value=policy)
    )
    return executor


def _session(usvc: SimpleNamespace, service: SimpleNamespace) -> AsyncMock:
    session = AsyncMock()
    session.flush = AsyncMock()
    session.get = AsyncMock(side_effect=[usvc, service])
    return session


@pytest.mark.asyncio
async def test_delivery_failure_defaults_to_balance(monkeypatch):
    usvc = SimpleNamespace(
        id=1,
        account_id=1,
        service_id=2,
        price=Decimal("100.00"),
        delivery_attempts=3,
        private_data={"charged_bonus": "0", "charged_balance": "0"},
    )
    service = SimpleNamespace(delivery="key")
    acc = SimpleNamespace(balance=Decimal("0"), bonus_balance=Decimal("0"))
    session = _session(usvc, service)
    monkeypatch.setattr("services.billing_executor.lock_account", AsyncMock(return_value=acc))
    monkeypatch.setattr("services.billing_executor.audit", AsyncMock())

    await _executor("balance")._compensate_delivery(session, usvc)

    assert acc.balance == Decimal("100.00")
    assert usvc.private_data["delivery_credit"]["mode"] == "balance"


@pytest.mark.asyncio
async def test_delivery_failure_can_require_review(monkeypatch):
    usvc = SimpleNamespace(
        id=1,
        account_id=1,
        service_id=2,
        price=Decimal("100.00"),
        delivery_attempts=3,
        private_data={},
    )
    service = SimpleNamespace(delivery="key")
    session = _session(usvc, service)
    lock = AsyncMock()
    monkeypatch.setattr("services.billing_executor.lock_account", lock)
    monkeypatch.setattr("services.billing_executor.audit", AsyncMock())

    await _executor("review")._compensate_delivery(session, usvc)

    lock.assert_not_awaited()
    assert usvc.private_data["delivery_credit"]["mode"] == "review"
    assert usvc.private_data["delivery_credit"]["amount"] == "0"
