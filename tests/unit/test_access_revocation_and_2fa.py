"""Регрессии доступа: отзыв access-JWT, 2FA-гейт и key-only действия."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

from dependencies.auth import get_current_acc
from dependencies.twofa import TOTP_SETUP_REQUIRED, require_2fa
from lifecycle.delivery.provider.key_service import KeyService
from security.sec import jwt as jwtu

pytestmark = pytest.mark.unit


def _cfg():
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
    return SimpleNamespace(
        JWT_PRIVATE_KEY=priv,
        jwt_public_keys=lambda: {"k1": pub},
        JWT_ALG="RS256",
        JWT_ISS="saviorbill-test",
        JWT_KID="k1",
    )


def _request(cfg, *, path="/api/v1/admin/users", app_token=None):
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=cfg)),
        headers={},
        cookies={},
        state=SimpleNamespace(app_token=app_token),
        url=SimpleNamespace(path=path),
    )


def _token(cfg, *, sid: str | None = None, sv: int = 0) -> str:
    extra: dict = {"session_version": sv}
    if sid is not None:
        extra["sid"] = sid
    return jwtu.make_access(
        "7", cfg.JWT_PRIVATE_KEY, cfg.JWT_ALG, ttl=60, iss=cfg.JWT_ISS, kid="k1", extra=extra
    )


@pytest.mark.asyncio
async def test_get_current_acc_rejects_revoked_session():
    cfg = _cfg()
    acc = SimpleNamespace(id=7, auth_session_version=0, role=None)
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=None), commit=AsyncMock()
    )
    mngr = SimpleNamespace(s=session, by_id=AsyncMock(return_value=acc))
    cred = SimpleNamespace(credentials=_token(cfg, sid="a" * 64))

    with pytest.raises(HTTPException) as exc:
        await get_current_acc(_request(cfg), cred=cred, mngr=mngr)

    assert exc.value.status_code == 401
    assert "revoked" in exc.value.detail


@pytest.mark.asyncio
async def test_get_current_acc_accepts_active_session():
    cfg = _cfg()
    acc = SimpleNamespace(id=7, auth_session_version=2, role=None)
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=2), commit=AsyncMock()
    )
    mngr = SimpleNamespace(s=session, by_id=AsyncMock(return_value=acc))
    cred = SimpleNamespace(credentials=_token(cfg, sid="b" * 64, sv=2))

    result = await get_current_acc(_request(cfg), cred=cred, mngr=mngr)

    assert result is acc
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_current_acc_rejects_stale_session_version():
    cfg = _cfg()
    acc = SimpleNamespace(id=7, auth_session_version=3, role=None)
    session = SimpleNamespace(scalar=AsyncMock(return_value=3), commit=AsyncMock())
    mngr = SimpleNamespace(s=session, by_id=AsyncMock(return_value=acc))
    cred = SimpleNamespace(credentials=_token(cfg, sid="c" * 64, sv=2))

    with pytest.raises(HTTPException) as exc:
        await get_current_acc(_request(cfg), cred=cred, mngr=mngr)

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_require_2fa_checks_admin_login_allowed_even_with_totp():
    cfg = _cfg()
    request = _request(cfg)
    acc = SimpleNamespace(
        totp_enabled=True,
        role=SimpleNamespace(admin_login_allowed=False, key="manager"),
    )
    settings = SimpleNamespace(get_bool=AsyncMock(return_value=True))

    with pytest.raises(HTTPException) as exc:
        await require_2fa(request, acc, settings)

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_require_2fa_blocks_app_token_when_totp_required():
    cfg = _cfg()
    request = _request(cfg, app_token=SimpleNamespace(id=1))
    acc = SimpleNamespace(
        totp_enabled=False,
        role=SimpleNamespace(admin_login_allowed=True, key="admin"),
    )
    settings = SimpleNamespace(get_bool=AsyncMock(return_value=True))

    with pytest.raises(HTTPException) as exc:
        await require_2fa(request, acc, settings)

    assert exc.value.status_code == 403
    assert exc.value.detail == TOTP_SETUP_REQUIRED


@pytest.mark.asyncio
async def test_require_2fa_allows_app_token_when_totp_not_required():
    cfg = _cfg()
    request = _request(cfg, app_token=SimpleNamespace(id=1))
    acc = SimpleNamespace(
        totp_enabled=False,
        role=SimpleNamespace(admin_login_allowed=True, key="admin"),
    )
    settings = SimpleNamespace(get_bool=AsyncMock(return_value=False))

    result = await require_2fa(request, acc, settings)
    assert result is acc


@pytest.mark.asyncio
async def test_key_service_rejects_lifecycle_actions():
    issuer = KeyService(session=AsyncMock())
    with pytest.raises(HTTPException) as exc:
        await issuer.run_action(SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), "start")
    assert exc.value.status_code == 400
