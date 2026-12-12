"""Операционная очередь админки."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from models.admin_tasks import AdminTasksMngr

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_open_creates_and_deduplicates_task():
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    session.scalar = AsyncMock(return_value=None)
    mngr = AdminTasksMngr(session)

    task = await mngr.open(
        task_type="payment_review",
        ref_type="payment",
        ref_id=10,
        payload={"reason": "missing_service"},
        required_perm="purchases.refund",
    )

    assert task.dedup_key == "payment_review:payment:10"
    session.add.assert_called_once_with(task)

    existing = SimpleNamespace(payload={}, severity="warning", required_perm=None)
    existing.updated_at = None
    session.scalar = AsyncMock(return_value=existing)
    updated = await mngr.open(
        task_type="payment_review",
        ref_type="payment",
        ref_id=10,
        payload={"reason": "underpayment"},
        required_perm="purchases.refund",
    )

    assert updated is existing
    assert existing.payload == {"reason": "underpayment"}


@pytest.mark.asyncio
async def test_resolve_sets_terminal_state():
    session = AsyncMock()
    session.flush = AsyncMock()
    mngr = AdminTasksMngr(session)
    task = SimpleNamespace(status="open")

    await mngr.resolve(task, actor_id=1, resolution="refunded", notes="ok")

    assert task.status == "resolved"
    assert task.resolution == "refunded"
    assert task.resolved_by == 1
    assert task.resolved_at is not None
