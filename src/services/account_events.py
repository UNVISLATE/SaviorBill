"""Account-scoped realtime events over Valkey Pub/Sub for the SSE stream."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import valkey.asyncio as valkey

from utils.degrade import VALKEY_ERRORS, note_degraded

ACCOUNT_EVENT_PREFIX = "sse:account:"


def account_event_channel(account_id: int) -> str:
    return f"{ACCOUNT_EVENT_PREFIX}{int(account_id)}"


async def publish_account_event(
    vk: valkey.Valkey,
    account_id: int,
    event: str,
    data: dict[str, Any],
    *,
    event_id: str | None = None,
) -> bool:
    """Publish a best-effort account event; DB state remains the source of truth."""
    payload = {
        "id": event_id or uuid.uuid4().hex,
        "event": event,
        "data": data,
        "ts": time.time(),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    try:
        await vk.publish(account_event_channel(account_id), raw)
        return True
    except VALKEY_ERRORS as exc:
        # Realtime is an accelerator; polling must still converge after a miss.
        note_degraded("account_events", exc)
        return False


async def publish_order_updated(
    vk: valkey.Valkey,
    account_id: int,
    order_id: int,
    service_id: int,
    status: str,
) -> bool:
    return await publish_account_event(
        vk,
        account_id,
        "order.updated",
        {
            "order_id": int(order_id),
            "service_id": int(service_id),
            "status": str(status),
        },
    )


__all__ = [
    "ACCOUNT_EVENT_PREFIX",
    "account_event_channel",
    "publish_account_event",
    "publish_order_updated",
]
