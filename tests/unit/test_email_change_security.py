"""Смена email: reauth, подтверждение и сохранение staff-роли."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from api.v1.user.me import patch_me
from dependencies.mail import VerifySvc
from enums import BaseRole
from schemas.auth import MePatch

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_patch_me_email_requires_current_password(monkeypatch):
    acc = SimpleNamespace(
        id=1,
        email="old@example.com",
        has_pass=True,
        pass_hash="hash",
        totp_enabled=False,
        role=SimpleNamespace(key="user", perms={}),
    )
    mngr = SimpleNamespace(
        s=AsyncMock(),
        by_email=AsyncMock(return_value=None),
        by_login=AsyncMock(return_value=None),
        set_role_key=AsyncMock(),
    )
    verify = SimpleNamespace(
        sender=SimpleNamespace(configured=True),
        request_email=AsyncMock(),
    )
    monkeypatch.setattr(
        "api.v1.user.me.verify_pass_async", AsyncMock(return_value=False)
    )

    with pytest.raises(HTTPException) as exc:
        await patch_me(
            request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())),
            body=MePatch(email="new@example.com", current_password="wrong"),
            acc=acc,
            mngr=mngr,
            verify=verify,
        )

    assert exc.value.status_code == 401
    assert acc.email == "old@example.com"


@pytest.mark.asyncio
async def test_patch_me_email_sends_confirmation_and_clears_verification(monkeypatch):
    acc = SimpleNamespace(
        id=1,
        email="old@example.com",
        has_pass=True,
        pass_hash="hash",
        totp_enabled=False,
        role=SimpleNamespace(key="user", perms={}),
    )
    mngr = SimpleNamespace(
        s=AsyncMock(),
        by_email=AsyncMock(return_value=None),
        by_login=AsyncMock(return_value=None),
        set_role_key=AsyncMock(),
    )
    verify = SimpleNamespace(
        sender=SimpleNamespace(configured=True),
        request_email=AsyncMock(),
    )
    monkeypatch.setattr(
        "api.v1.user.me.verify_pass_async", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        "api.v1.user.me.BannedEmailDomainsMngr.is_banned",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "api.v1.user.me.UserOauthMngr.list_for_account",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "api.v1.user.me.AccountEmailHistoryMngr.record_email",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "api.v1.user.me.account_response",
        AsyncMock(return_value="account"),
    )

    result = await patch_me(
        request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())),
        body=MePatch(email="new@example.com", current_password="secret"),
        acc=acc,
        mngr=mngr,
        verify=verify,
    )

    assert result == "account"
    assert acc.email == "new@example.com"
    assert acc.email_verified_at is None
    mngr.set_role_key.assert_awaited_once_with(acc, BaseRole.GUEST)
    verify.request_email.assert_awaited_once_with(acc, force=True)


@pytest.mark.asyncio
async def test_patch_me_email_rejects_oauth_only_without_2fa():
    acc = SimpleNamespace(
        id=1,
        email="old@example.com",
        has_pass=False,
        pass_hash=None,
        totp_enabled=False,
        role=SimpleNamespace(key="user", perms={}),
    )
    mngr = SimpleNamespace(s=AsyncMock())

    with pytest.raises(HTTPException) as exc:
        await patch_me(
            request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())),
            body=MePatch(email="new@example.com"),
            acc=acc,
            mngr=mngr,
            verify=SimpleNamespace(sender=SimpleNamespace(configured=True)),
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_verify_email_preserves_admin_role(monkeypatch):
    acc = SimpleNamespace(
        id=1,
        email="admin@example.com",
        role=SimpleNamespace(key=BaseRole.ADMIN),
        email_verified_at=None,
    )
    vk = SimpleNamespace(
        get=AsyncMock(return_value="123456"),
        delete=AsyncMock(),
        incr=AsyncMock(return_value=1),
    )
    session = AsyncMock()
    svc = VerifySvc(
        session=session,
        vk=vk,
        settings=SimpleNamespace(get_int=AsyncMock(return_value=6)),
        sender=MagicMock(),
        default_ttl=600,
    )
    set_role = AsyncMock()
    monkeypatch.setattr("models.user.UserMngr.set_role_key", set_role)
    monkeypatch.setattr(
        "models.account_email_history.AccountEmailHistoryMngr.mark_verified",
        AsyncMock(),
    )

    await svc.confirm_email(acc, "123456")

    set_role.assert_not_awaited()
    assert acc.email_verified_at is not None
