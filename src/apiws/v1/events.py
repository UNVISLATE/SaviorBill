"""``/api/ws/v1/events`` - общий канал realtime-событий админки."""

from __future__ import annotations

import asyncio
import contextlib
import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from valkey.exceptions import TimeoutError as ValkeyTimeoutError

from models.admin_tasks import AdminTasksMngr
from models.user import UserModel
from security.rbac import has_perm

from ..authctx import authenticate_ws, watch_session

router = APIRouter()

_OPERATIONS_CHANNEL = "admin:operations"
_TASK_CHANNELS = {
    "tasks:media": "media",
    "tasks:lua": "lua",
}
_CHANNEL_PERM = {
    "operations": "operations.read",
    "tasks:media": "system.tasks.tail.read",
    "tasks:lua": "system.tasks.tail.read",
}


def _visible(acc: UserModel, required: str | None) -> bool:
    if not required:
        return True
    if acc.role is not None and acc.role.key == "owner":
        return True
    return has_perm(acc.role.perms if acc.role else None, required)


def _requested_channels(ws: WebSocket) -> list[str]:
    raw = ws.query_params.get("channels")
    if not raw:
        return ["operations"]
    return [part.strip() for part in raw.split(",") if part.strip()]


async def _summary(ws: WebSocket, acc: UserModel) -> dict[str, int]:
    async with ws.app.state.db_sessionmaker() as session:
        rows = await AdminTasksMngr(session).list(limit=500)
    visible = [row for row in rows if _visible(acc, row.required_perm)]
    return {
        "type": "operations",
        "action": "snapshot",
        "visible": len(visible),
        "open": sum(1 for row in visible if row.status == "open"),
        "in_progress": sum(1 for row in visible if row.status == "in_progress"),
        "critical": sum(
            1 for row in visible if row.severity in ("critical", "error")
        ),
    }


async def _send_task_backlog(ws: WebSocket, channel: str) -> None:
    kind = _TASK_CHANNELS[channel]
    items = await ws.app.state.task_log.tail(kind, 100)
    await ws.send_json(
        {
            "type": "tasks",
            "channel": channel,
            "action": "backlog",
            "items": items,
        }
    )


async def _pump(
    ws: WebSocket, pubsub, channels: list[str]
) -> None:
    async for msg in pubsub.listen():
        if msg["type"] != "message":
            continue
        raw_channel = msg.get("channel")
        channel = (
            raw_channel.decode()
            if isinstance(raw_channel, bytes)
            else str(raw_channel)
        )
        try:
            if channel == _OPERATIONS_CHANNEL:
                await ws.send_text(msg["data"])
                continue
            kind = channel.rsplit(":", 1)[-1]
            event_channel = f"tasks:{kind}"
            if event_channel not in channels:
                continue
            try:
                item = json.loads(msg["data"])
            except (TypeError, ValueError):
                continue
            await ws.send_json(
                {
                    "type": "tasks",
                    "channel": event_channel,
                    "action": "event",
                    "item": item,
                }
            )
        except (WebSocketDisconnect, RuntimeError):
            return


@router.websocket("/events")
async def admin_events(ws: WebSocket) -> None:
    await ws.accept()
    result = await authenticate_ws(ws)
    if result is None:
        return
    acc, exp = result

    requested = _requested_channels(ws)
    unknown = [channel for channel in requested if channel not in _CHANNEL_PERM]
    channels = [channel for channel in requested if channel in _CHANNEL_PERM]
    if unknown:
        await ws.send_json(
            {
                "type": "error",
                "detail": f"unknown channels: {', '.join(unknown)}",
            }
        )
    if not channels:
        await ws.close(code=4400)
        return

    required_perms = tuple({_CHANNEL_PERM[channel] for channel in channels})
    if not all(_visible(acc, perm) for perm in required_perms):
        await ws.close(code=4401)
        return

    await ws.send_json({"type": "ready", "channels": channels})
    if "operations" in channels:
        await ws.send_json(await _summary(ws, acc))
    for channel in channels:
        if channel in _TASK_CHANNELS:
            await _send_task_backlog(ws, channel)

    watchdog = asyncio.create_task(
        watch_session(
            ws,
            acc.id,
            exp,
            required_perms,
            session_id=getattr(acc, "_auth_sid", None),
            token_session_version=getattr(acc, "_auth_session_version", None),
        )
    )
    pubsub = ws.app.state.valkey.pubsub()
    pubsub_channels = []
    if "operations" in channels:
        pubsub_channels.append(_OPERATIONS_CHANNEL)
    pubsub_channels.extend(
        f"tasklog:events:{_TASK_CHANNELS[channel]}"
        for channel in channels
        if channel in _TASK_CHANNELS
    )
    listener: asyncio.Task | None = None
    try:
        await pubsub.subscribe(*pubsub_channels)
        listener = asyncio.create_task(_pump(ws, pubsub, channels))
        done, pending = await asyncio.wait(
            {watchdog, listener},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError, ValkeyTimeoutError):
                await task
        for task in done:
            try:
                task.result()
            except ValkeyTimeoutError:
                pass
    finally:
        if listener is not None:
            listener.cancel()
            with contextlib.suppress(asyncio.CancelledError, ValkeyTimeoutError):
                await listener
        watchdog.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog
        await pubsub.unsubscribe(*pubsub_channels)
        await pubsub.aclose()


__all__ = ["router"]
