"""Transactional outbox для триггерных событий (исполняются фоновым worker'ом)."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from services.scheduler_outbox import ScheduledTasksMngr
from utils.datetime_utils import utc_now


async def enqueue_trigger_event(
    session: AsyncSession,
    event: str,
    ctx: dict[str, Any],
    *,
    event_id: str | None = None,
    max_attempts: int = 3,
) -> str:
    """Положить событие триггеров в scheduled_tasks в текущей транзакции."""
    eid = event_id or uuid.uuid4().hex
    await ScheduledTasksMngr(session).upsert(
        dedup_key=f"trg:{eid}"[:128],
        task_kind="trigger_event",
        ref_id=None,
        run_at=utc_now(),
        payload={"event": str(event), "ctx": dict(ctx or {}), "event_id": eid},
        max_attempts=max_attempts,
        rearm=True,
    )
    return eid


__all__ = ["enqueue_trigger_event"]
