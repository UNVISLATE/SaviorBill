"""Юнит-тесты P0-3: auth release, settings negative-cache, lazy mail, pool timeout."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import TimeoutError as SATimeoutError

from dependencies.auth import get_current_acc
from middleware.request_tracker import RequestTrackerMiddleware
from models.system_settings import SystemSettingsMngr, _L1_CACHE
from core.config import AppConfig
from security.sec import jwt as jwtu
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

pytestmark = pytest.mark.unit


def _rsa_pair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    pub = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return priv, pub


@pytest.mark.asyncio
async def test_get_current_acc_commits_db_read_before_return() -> None:
    priv, pub = _rsa_pair()
    cfg = AppConfig(JWT_PRIVATE_KEY=priv, JWT_PUBLIC_KEY=pub, JWT_KID="k1")
    token = jwtu.make_access("1", priv, cfg.JWT_ALG, ttl=60, iss=cfg.JWT_ISS, kid="k1")
    acc = SimpleNamespace(id=1, role=None)

    class _Mngr:
        def __init__(self):
            self.s = SimpleNamespace(commit=AsyncMock())

        async def by_id(self, acc_id):
            return acc if acc_id == 1 else None

    mngr = _Mngr()
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=cfg)),
        cookies={},
        headers={},
        state=SimpleNamespace(),
    )
    result = await get_current_acc(
        request, cred=SimpleNamespace(credentials=token), mngr=mngr
    )
    assert result is acc
    mngr.s.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_settings_negative_cache_shared_and_invalidated() -> None:
    vk = AsyncMock()
    vk.get = AsyncMock(side_effect=[None, None, None, "1", None, "1"])
    vk.set = AsyncMock()
    vk.delete = AsyncMock()
    session = MagicMock()
    session.get = AsyncMock(return_value=None)
    session.add = MagicMock()
    session.flush = AsyncMock()
    box = SimpleNamespace(open=lambda v: v, seal=lambda v: v)
    _L1_CACHE.clear()
    mngr = SystemSettingsMngr(session, vk, box, cache_ttl=300)

    assert await mngr.get("auth.lockout.max_attempts", "5") == "5"
    assert session.get.await_count == 1
    vk.set.assert_awaited_once_with("settings:miss:auth.lockout.max_attempts", "1", ex=8)

    # Второй инстанс/менеджер видит отрицательный кэш и не ходит в БД.
    mngr2 = SystemSettingsMngr(session, vk, box, cache_ttl=300)
    assert await mngr2.get("auth.lockout.max_attempts", "5") == "5"
    assert session.get.await_count == 1

    # set() пишет положительный кэш и сбрасывает miss.
    await mngr.set("auth.lockout.max_attempts", "7")
    vk.set.assert_awaited_with("settings:auth.lockout.max_attempts", "7", ex=300)
    vk.delete.assert_awaited_with("settings:miss:auth.lockout.max_attempts")

    await mngr.invalidate("auth.lockout.max_attempts")
    vk.delete.assert_awaited_with(
        "settings:auth.lockout.max_attempts",
        "settings:miss:auth.lockout.max_attempts",
    )


@pytest.mark.asyncio
async def test_lazy_mail_not_built_until_email_trigger_fires() -> None:
    from lifecycle.notifications.sender import EmailSender
    from lifecycle.triggers import TriggerDispatcher
    from lifecycle.triggers.email_action import EmailAction

    calls = []

    async def _factory():
        calls.append("built")
        mail = SimpleNamespace(configured=True, send=AsyncMock())
        return mail

    templates = SimpleNamespace(by_id=AsyncMock(return_value=None))
    sender = EmailSender(_factory, templates)
    assert calls == []

    class _TrigMngr:
        async def by_event(self, event):
            return []

    disp = TriggerDispatcher(_TrigMngr(), {"email": EmailAction(sender, templates)})
    assert await disp.fire("order.created", {}) == 0
    assert calls == []


@pytest.mark.asyncio
async def test_pool_timeout_middleware_returns_503() -> None:
    messages = []

    async def _app(scope, receive, send):
        raise SATimeoutError("QueuePool limit reached")

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(message):
        messages.append(message)

    mw = RequestTrackerMiddleware(_app)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/catalog/services",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1234),
        "app": SimpleNamespace(state=SimpleNamespace(valkey=None)),
    }
    await mw(scope, _receive, _send)
    start = messages[0]
    assert start["type"] == "http.response.start"
    assert start["status"] == 503
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    assert headers["retry-after"] == "1"
    assert b"database is temporarily overloaded" in messages[1]["body"]
