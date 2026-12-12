"""``/api/ws/v1/events`` — общий канал realtime-событий админки."""

from __future__ import annotations

import asyncio
import contextlib

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from models.admin_tasks import AdminTasksMngr
from models.user import UserModel
from security.rbac import has_perm

from ..authctx import authorize_ws, watch_session

router = APIRouter()

_CHANNEL = "admin:operations"
_REQUIRED_PERM = "operations.read"


def _visible(acc: UserModel, required: str | None) -> bool:
    if not required:
        return True
    if acc.role is not None and acc.role.key == "owner":
        return True
    return has_perm(acc.role.perms if acc.role else None, required)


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


@router.websocket("/events")
async def admin_events(ws: WebSocket) -> None:
    await ws.accept()
    result = await authorize_ws(ws, _REQUIRED_PERM)
    if result is None:
        return
    acc, exp = result

    await ws.send_json({"type": "ready"})
    await ws.send_json(await _summary(ws, acc))

    watchdog = asyncio.create_task(
        watch_session(ws, acc.id, exp, _REQUIRED_PERM)
    )
    pubsub = ws.app.state.valkey.pubsub()
    try:
        await pubsub.subscribe(_CHANNEL)
        async for msg in pubsub.listen():
            if msg["type"] != "message":
                continue
            try:
                await ws.send_text(msg["data"])
            except WebSocketDisconnect:
                break
    finally:
        watchdog.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog
        await pubsub.unsubscribe(_CHANNEL)
        await pubsub.aclose()


__all__ = ["router"]
