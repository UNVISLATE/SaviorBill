"""Юнит-тесты P0-2: ошибка сохранения delivery failure не должна терять задачу."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.billing_consumer import BillingTaskConsumer
from services.billing_executor import BillingExecutor

pytestmark = pytest.mark.unit


def _cfg() -> SimpleNamespace:
    return SimpleNamespace(
        BUS_SIGNING_KEY="",
        BILLING_CONCURRENCY=1,
        BILLING_READY_STREAM="billing:tasks:ready",
        BILLING_READY_GROUP="billingexecutors",
        BILLING_QUEUE_DLQ="billing:queue:dead",
        BILLING_TASK_LEASE_SEC=180,
    )


@pytest.mark.asyncio
async def test_fail_service_delivery_propagates_persist_error() -> None:
    executor = BillingExecutor(AsyncMock(), _cfg())

    def _boom():
        raise RuntimeError("db unavailable")

    with pytest.raises(RuntimeError, match="db unavailable"):
        await executor._fail_service_delivery(_boom, 42, RuntimeError("delivery error"))


@pytest.mark.asyncio
async def test_process_entry_does_not_ack_when_failure_persist_failed() -> None:
    consumer = BillingTaskConsumer(MagicMock(), AsyncMock(), _cfg())
    consumer.handle_message = AsyncMock(side_effect=RuntimeError("boom"))
    consumer._handle_failure = AsyncMock(return_value=False)

    await consumer._process_entry("1-0", {"task_id": "42", "task_kind": "svc_deliver"})

    consumer._handle_failure.assert_awaited_once()
    consumer.vk.xack.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_entry_acks_after_failure_persisted() -> None:
    consumer = BillingTaskConsumer(MagicMock(), AsyncMock(), _cfg())
    consumer.handle_message = AsyncMock(side_effect=RuntimeError("boom"))
    consumer._handle_failure = AsyncMock(return_value=True)

    await consumer._process_entry("2-0", {"task_id": "42", "task_kind": "svc_deliver"})

    consumer._handle_failure.assert_awaited_once()
    consumer.vk.xack.assert_awaited_once_with(
        "billing:tasks:ready", "billingexecutors", "2-0"
    )


@pytest.mark.asyncio
async def test_handle_failure_returns_false_when_db_fails() -> None:
    cfg = _cfg()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(side_effect=RuntimeError("db down"))
    ctx.__aexit__ = AsyncMock(return_value=None)
    sm = MagicMock(return_value=ctx)
    consumer = BillingTaskConsumer(sm, AsyncMock(), cfg)

    handled = await consumer._handle_failure(42, RuntimeError("delivery error"))

    assert handled is False


@pytest.mark.asyncio
async def test_lease_heartbeat_extends_processing_task(monkeypatch) -> None:
    session = AsyncMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=None)
    sm = MagicMock(return_value=ctx)
    consumer = BillingTaskConsumer(sm, AsyncMock(), _cfg())

    monkeypatch.setattr(
        "services.billing_consumer.asyncio.sleep",
        AsyncMock(side_effect=[None, asyncio.CancelledError()]),
    )
    await consumer._heartbeat_lease(42, 3)

    session.execute.assert_awaited_once()
    session.commit.assert_awaited_once()
