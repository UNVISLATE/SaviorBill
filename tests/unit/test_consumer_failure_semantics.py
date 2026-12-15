"""Надёжность консьюмеров: failure/version, DLQ после commit, ACK после обработки."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.billing_consumer import BillingTaskConsumer
from services.media_job_events import MediaJobEvents
from services.media_results import MediaResults

pytestmark = pytest.mark.unit


def _consumer_cfg():
    return SimpleNamespace(
        BUS_SIGNING_KEY="",
        BILLING_CONCURRENCY=1,
        BILLING_READY_STREAM="billing:tasks:ready",
        BILLING_READY_GROUP="billingexecutors",
        BILLING_QUEUE_DLQ="billing:queue:dead",
        BILLING_TASK_LEASE_SEC=180,
    )


class _SessionCtx:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_handle_failure_ignores_stale_version():
    task = SimpleNamespace(
        id=1,
        dedup_key="dlv:1",
        task_kind="svc_deliver",
        ref_id=1,
        status="processing",
        version=5,
        attempts=1,
        max_attempts=3,
        locked_until=None,
        last_error=None,
        run_at=None,
        updated_at=None,
    )
    session = MagicMock()
    session.scalar = AsyncMock(return_value=task)
    session.commit = AsyncMock()
    consumer = BillingTaskConsumer(
        lambda: _SessionCtx(session), AsyncMock(), _consumer_cfg()
    )

    ok = await consumer._handle_failure(
        1, RuntimeError("late error"), msg_version=4
    )

    assert ok is True
    assert task.status == "processing"
    assert task.attempts == 1
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_failure_does_not_retry_done_task():
    task = SimpleNamespace(
        id=2,
        dedup_key="med:2",
        task_kind="med_expire",
        ref_id=2,
        status="done",
        version=1,
        attempts=0,
        max_attempts=3,
        locked_until=None,
        last_error=None,
        run_at=None,
        updated_at=None,
    )
    session = MagicMock()
    session.scalar = AsyncMock(return_value=task)
    session.commit = AsyncMock()
    consumer = BillingTaskConsumer(
        lambda: _SessionCtx(session), AsyncMock(), _consumer_cfg()
    )

    ok = await consumer._handle_failure(2, RuntimeError("post-commit"), msg_version=1)

    assert ok is True
    assert task.status == "done"
    assert task.attempts == 0
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_failure_publishes_dlq_after_commit_and_respects_publish_failure():
    task = SimpleNamespace(
        id=3,
        dedup_key="svc:3",
        task_kind="svc_expire",
        ref_id=3,
        status="processing",
        version=1,
        attempts=4,
        max_attempts=5,
        locked_until=None,
        last_error=None,
        run_at=None,
        updated_at=None,
    )
    session = MagicMock()
    session.scalar = AsyncMock(return_value=task)
    events: list[str] = []

    async def _commit():
        events.append("commit")

    session.commit = AsyncMock(side_effect=_commit)
    vk = AsyncMock()

    async def _xadd(*args, **kwargs):
        events.append("dlq")

    vk.xadd = AsyncMock(side_effect=_xadd)
    consumer = BillingTaskConsumer(lambda: _SessionCtx(session), vk, _consumer_cfg())

    ok = await consumer._handle_failure(3, RuntimeError("boom"), msg_version=1)

    assert ok is True
    assert task.status == "dead"
    assert events == ["commit", "dlq"]

    # Ошибка публикации DLQ после commit не должна считаться успешным done/ack.
    task2 = SimpleNamespace(**{**task.__dict__, "version": 1, "attempts": 4, "status": "processing"})
    session2 = MagicMock()
    session2.scalar = AsyncMock(return_value=task2)
    session2.commit = AsyncMock()
    vk2 = AsyncMock()
    vk2.xadd = AsyncMock(side_effect=RuntimeError("valkey down"))
    consumer2 = BillingTaskConsumer(lambda: _SessionCtx(session2), vk2, _consumer_cfg())

    ok2 = await consumer2._handle_failure(3, RuntimeError("boom"), msg_version=1)
    assert ok2 is False


@pytest.mark.asyncio
async def test_media_job_events_does_not_ack_failed_processing():
    cfg = SimpleNamespace(
        MEDIA_JOB_EVENTS_STREAM="media:job:events",
        MEDIA_JOB_EVENTS_GROUP="billing",
        BUS_SIGNING_KEY="",
    )
    vk = AsyncMock()
    events = MediaJobEvents(AsyncMock(), vk, cfg)
    events._handle = AsyncMock(side_effect=RuntimeError("db down"))

    await events._process_entry("1-0", {"op": "convert", "token": "t", "state": "ready"})

    vk.xack.assert_not_awaited()


@pytest.mark.asyncio
async def test_media_job_events_ack_error_does_not_crash_and_acks_success():
    cfg = SimpleNamespace(
        MEDIA_JOB_EVENTS_STREAM="media:job:events",
        MEDIA_JOB_EVENTS_GROUP="billing",
        BUS_SIGNING_KEY="",
    )
    vk = AsyncMock()
    vk.xack = AsyncMock(side_effect=RuntimeError("valkey down"))
    events = MediaJobEvents(AsyncMock(), vk, cfg)
    events._handle = AsyncMock()

    await events._process_entry("1-0", {"op": "convert", "token": "t", "state": "ready"})

    events._handle.assert_awaited_once()
    vk.xack.assert_awaited_once()


@pytest.mark.asyncio
async def test_media_results_ack_error_does_not_release_claim():
    cfg = SimpleNamespace(
        MEDIA_RESULT_STREAM="media:results",
        MEDIA_RESULT_GROUP="billing",
        MEDIA_RESULT_DLQ="media:results:dead",
        MEDIA_RESULT_MAX_ATTEMPTS=3,
        BUS_SIGNING_KEY="",
        instance_id="test",
    )
    vk = AsyncMock()
    vk.xack = AsyncMock(side_effect=RuntimeError("valkey down"))
    results = MediaResults(AsyncMock(), vk, cfg)
    results._handle = AsyncMock()
    results._on_failure = AsyncMock(return_value=False)

    await results._process_entry("2-0", {"op": "convert", "token": "t"})

    results._handle.assert_awaited_once()
    results._on_failure.assert_not_awaited()
    vk.xack.assert_awaited_once()
