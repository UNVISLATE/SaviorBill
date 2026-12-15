"""``GET /api/ws/v1/tasks/{kind}`` - realtime-хвост журнала задач (WS)."""

from __future__ import annotations

import asyncio
import contextlib

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from valkey.exceptions import TimeoutError as ValkeyTimeoutError

from security.rbac import reg_perm

from ..authctx import authorize_ws, watch_session

router = APIRouter()

_KINDS = ("media", "lua")
_REQUIRED_PERM = reg_perm("system.tasks.tail.read")


async def _pump(ws: WebSocket, pubsub) -> None:
    async for msg in pubsub.listen():
        if msg["type"] != "message":
            continue
        try:
            await ws.send_text(msg["data"])
        except (WebSocketDisconnect, RuntimeError):
            return


@router.websocket("/tasks/{kind}")
async def tail_tasks(ws: WebSocket, kind: str) -> None:
    if kind not in _KINDS:
        await ws.close(code=4404)
        return

    await ws.accept()
    result = await authorize_ws(ws, _REQUIRED_PERM)
    if result is None:
        return
    acc, exp = result

    task_log = ws.app.state.task_log
    await ws.send_json({"type": "backlog", "items": await task_log.tail(kind, 100)})

    watchdog = asyncio.create_task(
        watch_session(
            ws,
            acc.id,
            exp,
            _REQUIRED_PERM,
            session_id=getattr(acc, "_auth_sid", None),
            token_session_version=getattr(acc, "_auth_session_version", None),
        )
    )
    vk = ws.app.state.valkey
    pubsub = vk.pubsub()
    listener: asyncio.Task | None = None
    try:
        await pubsub.subscribe(f"tasklog:events:{kind}")
        listener = asyncio.create_task(_pump(ws, pubsub))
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
        await pubsub.unsubscribe(f"tasklog:events:{kind}")
        await pubsub.aclose()


__all__ = ["router"]
