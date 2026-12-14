"""Authorized account SSE stream for realtime order/payment hints."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import anyio
import valkey.asyncio as valkey
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from valkey.exceptions import TimeoutError as ValkeyTimeoutError

from models.auth_sessions import AuthSessionModel
from models.user import UserMngr
from security.rbac import has_perm
from security.sec import jwt as jwtu
from security.sec.cookies import ACCESS_COOKIE
from services.account_events import account_event_channel
from utils.datetime_utils import utc_now
from utils.degrade import VALKEY_ERRORS

log = logging.getLogger("saviorbill.sse")

router = APIRouter()

_READ_PERMS = ("user.profile.read", "user.services.read", "user.purchases.read")
_ACCOUNT_SLOT = "sse:conn:account:"
_IP_SLOT = "sse:conn:ip:"
_ACQUIRE_SLOT_SCRIPT = """
local c = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[1])
if c > tonumber(ARGV[2]) then
  c = redis.call('DECR', KEYS[1])
  if c <= 0 then
    redis.call('DEL', KEYS[1])
  end
  return 0
end
return 1
"""
_RELEASE_SLOT_SCRIPT = """
local c = redis.call('DECR', KEYS[1])
if c <= 0 then
  redis.call('DEL', KEYS[1])
  return 0
end
return c
"""


def _allowed(acc) -> bool:  # noqa: ANN001 - UserModel
    if not acc.is_active:
        return False
    perms = acc.role.perms if acc.role else None
    return any(has_perm(perms, perm) for perm in _READ_PERMS)


def _token(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    return request.cookies.get(ACCESS_COOKIE)


def _claims(request: Request) -> jwtu.JWTToken:
    cfg = request.app.state.settings
    token = _token(request)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bearer required")
    try:
        claims = jwtu.decode_jwt(
            token, cfg.jwt_public_keys(), cfg.JWT_ALG, cfg.JWT_ISS
        )
    except jwtu.InvalidJWT:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token") from None
    if claims.typ != jwtu.ACCESS:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "access token required")
    return claims


async def _authorize(
    request: Request, account_id: int, session_id: str | None
) -> bool:
    async with request.app.state.db_sessionmaker() as session:
        acc = await UserMngr(session).by_id(account_id)
        if acc is None or not _allowed(acc):
            return False
        if session_id:
            session_version = await session.scalar(
                select(AuthSessionModel.session_version).where(
                    AuthSessionModel.account_id == account_id,
                    AuthSessionModel.refresh_jti_hash == session_id,
                    AuthSessionModel.revoked_at.is_(None),
                    AuthSessionModel.expires_at > utc_now(),
                )
            )
            if session_version is None or int(session_version) != int(
                getattr(acc, "auth_session_version", 0)
            ):
                return False
    return True


async def _acquire_slot(
    vk: valkey.Valkey, key: str, limit: int, ttl: int
) -> bool:
    result = await vk.eval(_ACQUIRE_SLOT_SCRIPT, 1, key, int(ttl), int(limit))
    return bool(int(result or 0))


async def _release_slot(vk: valkey.Valkey, key: str) -> None:
    try:
        await vk.eval(_RELEASE_SLOT_SCRIPT, 1, key)
    except VALKEY_ERRORS as exc:
        log.debug("sse: failed to release slot %s: %s", key, exc)


async def _release_slots(vk: valkey.Valkey, keys: list[str] | tuple[str, ...]) -> None:
    for key in keys:
        await _release_slot(vk, key)


def _frame(payload: dict[str, Any]) -> str:
    event_id = str(payload.get("id") or "")
    event = str(payload.get("event") or "message")
    data = payload.get("data")
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    lines = []
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {raw}")
    return "\n".join(lines) + "\n\n"


async def _stream(
    request: Request,
    account_id: int,
    session_id: str | None,
    exp: int,
    slot_keys: tuple[str, str],
    vk: valkey.Valkey,
) -> AsyncIterator[str]:
    cfg = request.app.state.settings
    channel = account_event_channel(account_id)
    pubsub = vk.pubsub()
    deadline = time.monotonic() + max(1, cfg.SSE_MAX_LIFETIME_SEC)
    last_check = time.monotonic()
    try:
        try:
            await pubsub.subscribe(channel)
        except VALKEY_ERRORS as exc:
            log.warning(
                "sse: subscribe failed account=%s: %s", account_id, exc
            )
            return
        yield "retry: 3000\n\n"
        while True:
            now = time.monotonic()
            if now >= deadline or time.time() >= exp:
                return
            if await request.is_disconnected():
                return
            timeout = min(
                float(cfg.SSE_HEARTBEAT_SEC), max(0.1, deadline - now)
            )
            try:
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=timeout
                )
            except (asyncio.TimeoutError, ValkeyTimeoutError):
                message = None
            except VALKEY_ERRORS as exc:
                log.debug(
                    "sse: pubsub read failed account=%s: %s", account_id, exc
                )
                return
            if message is None:
                yield ": ping\n\n"
            elif message.get("type") == "message":
                raw = message.get("data")
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    payload = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(payload, dict):
                    yield _frame(payload)
            if time.monotonic() - last_check >= cfg.SSE_AUTH_RECHECK_SEC:
                last_check = time.monotonic()
                try:
                    allowed = await _authorize(request, account_id, session_id)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - fail closed on recheck error
                    log.exception(
                        "sse: authorization recheck failed account=%s", account_id
                    )
                    return
                if not allowed:
                    return
    except asyncio.CancelledError:
        raise
    finally:
        with anyio.CancelScope(shield=True):
            try:
                await pubsub.aclose()
            except (*VALKEY_ERRORS, RuntimeError) as exc:
                log.debug(
                    "sse: pubsub close failed account=%s: %s", account_id, exc
                )
            await _release_slots(vk, slot_keys)


@router.get(
    "/events/stream",
    summary="Account realtime events (SSE)",
    description=(
        "Authorized server-sent event stream for the current account. "
        "Events are hints; REST state remains authoritative and polling is the fallback."
    ),
)
async def account_events_stream(request: Request) -> StreamingResponse:
    cfg = request.app.state.settings
    if not cfg.SSE_ENABLED:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "events stream is disabled")
    claims = _claims(request)
    try:
        account_id = int(claims.sub)
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token") from None
    session_raw = claims.extra.get("sid")
    session_id = str(session_raw) if session_raw else None
    exp = int(claims.exp)

    ip = request.client.host if request.client else "unknown"
    slot_keys = (f"{_ACCOUNT_SLOT}{account_id}", f"{_IP_SLOT}{ip}")
    ttl = max(60, cfg.SSE_MAX_LIFETIME_SEC + 30)
    vk: valkey.Valkey = request.app.state.valkey
    acquired: list[str] = []
    try:
        if not await _acquire_slot(
            vk, slot_keys[0], cfg.SSE_MAX_CONNECTIONS_PER_ACCOUNT, ttl
        ):
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "too many streams",
                headers={"Retry-After": "5"},
            )
        acquired.append(slot_keys[0])
        if not await _acquire_slot(
            vk, slot_keys[1], cfg.SSE_MAX_CONNECTIONS_PER_IP, ttl
        ):
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "too many streams",
                headers={"Retry-After": "5"},
            )
        acquired.append(slot_keys[1])
        if not await _authorize(request, account_id, session_id):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "account unavailable")
    except HTTPException:
        await _release_slots(vk, acquired)
        raise
    except VALKEY_ERRORS as exc:
        await _release_slots(vk, acquired)
        log.warning(
            "sse: connection setup unavailable account=%s: %s", account_id, exc
        )
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "events stream unavailable",
            headers={"Retry-After": "5"},
        ) from None
    except Exception:
        await _release_slots(vk, acquired)
        raise

    return StreamingResponse(
        _stream(
            request,
            account_id,
            session_id,
            exp,
            (acquired[0], acquired[1]),
            vk,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


__all__ = ["router"]
