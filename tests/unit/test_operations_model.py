"""Unit-тесты модели/сервиса асинхронных операций."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from enums import OperationKind, OperationStatus
from models.operations import OperationModel
from schemas.operations import Operation
from services.operations import (
    create_operation,
    enqueue_operation_task,
    finish_operation,
    hash_operation_request,
    mark_operation_processing,
    publish_operation_updated,
)

pytestmark = pytest.mark.unit


def _op(**kw):
    now = datetime.now(timezone.utc)
    base = dict(
        id=1,
        account_id=5,
        actor_id=None,
        kind=OperationKind.SERVICE_RENEW,
        target_type="user_service",
        target_id=10,
        status=OperationStatus.PENDING,
        request_payload={},
        result_payload=None,
        error_code=None,
        error_message=None,
        idempotency_key=None,
        request_hash=None,
        created_at=now,
        started_at=None,
        finished_at=None,
        updated_at=now,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_hash_operation_request_is_stable_and_order_independent():
    assert hash_operation_request({"a": 1, "b": 2}) == hash_operation_request(
        {"b": 2, "a": 1}
    )
    assert hash_operation_request({"a": 1}) != hash_operation_request({"a": 2})


@pytest.mark.asyncio
async def test_create_operation_creates_and_flushes():
    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    session.add = MagicMock()
    session.flush = AsyncMock()

    op, created = await create_operation(
        session,
        account_id=5,
        actor_id=7,
        kind=OperationKind.SERVICE_RENEW,
        target_type="user_service",
        target_id=10,
        request_payload={"price": "10.00"},
        idempotency_key="idem-key-12345",
        request_hash="h",
    )

    assert created is True
    assert isinstance(op, OperationModel)
    assert op.status == OperationStatus.PENDING
    session.add.assert_called_once_with(op)
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_operation_returns_existing_idempotent_and_rejects_changed_request():
    existing = _op(idempotency_key="idem-key-12345", request_hash="h1")
    session = MagicMock()
    session.scalar = AsyncMock(return_value=existing)

    op, created = await create_operation(
        session,
        account_id=5,
        actor_id=None,
        kind=OperationKind.SERVICE_RENEW,
        target_type="user_service",
        target_id=10,
        idempotency_key="idem-key-12345",
        request_hash="h1",
    )
    assert created is False
    assert op is existing

    with pytest.raises(HTTPException) as exc:
        await create_operation(
            session,
            account_id=5,
            actor_id=None,
            kind=OperationKind.SERVICE_RENEW,
            target_type="user_service",
            target_id=10,
            idempotency_key="idem-key-12345",
            request_hash="h2",
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_create_operation_rejects_active_target_conflict():
    active = _op(kind=OperationKind.SERVICE_ACTION, idempotency_key=None)
    session = MagicMock()
    session.scalar = AsyncMock(return_value=active)

    with pytest.raises(HTTPException) as exc:
        await create_operation(
            session,
            account_id=5,
            actor_id=None,
            kind=OperationKind.SERVICE_RENEW,
            target_type="user_service",
            target_id=10,
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_enqueue_operation_task_uses_stable_dedup_and_operation_payload(monkeypatch):
    calls = []

    async def _upsert(self, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(
        "services.operations.ScheduledTasksMngr.upsert", _upsert
    )
    session = AsyncMock()
    op = _op(id=42)

    await enqueue_operation_task(session, op)

    assert calls[0]["dedup_key"] == "op:42"
    assert calls[0]["task_kind"] == "operation"
    assert calls[0]["ref_id"] == 42
    assert calls[0]["payload"] == {"operation_id": 42, "kind": OperationKind.SERVICE_RENEW}


def test_finish_and_operation_schema():
    op = _op()
    mark_operation_processing(op)
    assert op.status == OperationStatus.PROCESSING
    assert op.started_at is not None

    finish_operation(
        op,
        status=OperationStatus.SUCCEEDED,
        result_payload={"order_id": 10},
    )
    assert op.status == OperationStatus.SUCCEEDED
    assert op.finished_at is not None
    dto = Operation.from_model(op)
    assert dto.result == {"order_id": 10}


@pytest.mark.asyncio
async def test_publish_operation_updated_sends_sse_hint():
    vk = AsyncMock()
    op = _op(status=OperationStatus.SUCCEEDED, result_payload={"x": 1})

    ok = await publish_operation_updated(vk, op)

    assert ok is True
    vk.publish.assert_awaited_once()
    channel, raw = vk.publish.await_args.args
    assert channel == "sse:account:5"
    assert '"event":"operation.updated"' in raw
    assert '"operation_id":1' in raw
    assert '"status":"succeeded"' in raw
