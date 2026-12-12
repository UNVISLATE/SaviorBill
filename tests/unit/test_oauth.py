"""Тесты Этапа B: чистка легаси-полей OAuth-провайдера, иконка, LuaRequest в start."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.requests import Request

from dependencies.oauth import OAuthSvc, build_lua_request
from models.oauth_providers import OAuthProvidersModel
from schemas.oauth import Provider
from schemas.oauth_provider import OAuthProvider, OAuthProviderCreate, OAuthProviderPatch

pytestmark = pytest.mark.unit


def _asgi_request(
    method: str = "GET",
    query: str = "a=1&b=2",
    headers: list[tuple[bytes, bytes]] | None = None,
    client: tuple[str, int] | None = ("1.2.3.4", 12345),
) -> Request:
    scope = {
        "type": "http",
        "method": method,
        "path": "/api/v1/oauth/google",
        "query_string": query.encode(),
        "headers": headers or [(b"user-agent", b"pytest")],
        "client": client,
    }
    return Request(scope)


class TestBuildLuaRequest:
    def test_builds_full_request_data(self) -> None:
        req = _asgi_request()
        lr = build_lua_request(req)
        assert lr.method == "GET"
        assert lr.ip == "1.2.3.4"
        assert lr.headers.get("user-agent") == "pytest"
        assert lr.query == {"a": "1", "b": "2"}
        # start — GET-редирект без тела, но контейнер body всегда присутствует
        assert lr.body == {}

    def test_no_client_gives_none_ip(self) -> None:
        req = _asgi_request(client=None)
        lr = build_lua_request(req)
        assert lr.ip is None

    def test_headers_lowercased(self) -> None:
        req = _asgi_request(headers=[(b"X-Custom", b"Value")])
        lr = build_lua_request(req)
        assert lr.headers == {"x-custom": "Value"}


class TestOAuthProvidersModelLegacyFieldsRemoved:
    def test_legacy_columns_absent(self) -> None:
        cols = {c.name for c in OAuthProvidersModel.__table__.columns}
        for legacy in (
            "parent_id",
            "client_id",
            "client_secret_enc",
            "issuer",
            "authorize_url",
            "token_url",
            "userinfo_url",
            "jwks_uri",
        ):
            assert legacy not in cols, f"легаси-поле {legacy} должно быть удалено"

    def test_icon_media_id_present_and_nullable(self) -> None:
        col = OAuthProvidersModel.__table__.columns["icon_media_id"]
        assert col.nullable is True
        fks = list(col.foreign_keys)
        assert len(fks) == 1
        assert fks[0].column.table.name == "system_media"


class TestOAuthProviderSchemas:
    def test_create_accepts_icon_media_id(self) -> None:
        body = OAuthProviderCreate(slug="google", script_id=1, icon_media_id=42)
        assert body.icon_media_id == 42

    def test_create_icon_optional(self) -> None:
        body = OAuthProviderCreate(slug="google", script_id=1)
        assert body.icon_media_id is None

    def test_patch_accepts_icon_media_id_null_to_clear(self) -> None:
        body = OAuthProviderPatch(icon_media_id=None)
        assert "icon_media_id" in body.model_fields_set
        assert body.icon_media_id is None

    def test_from_model_with_icon(self) -> None:
        media = SimpleNamespace(token="tok123")
        m = SimpleNamespace(
            id=1,
            slug="google",
            title="Google",
            enabled=True,
            script_id=5,
            script_version=None,
            icon_media_id=7,
            icon=media,
            scopes="openid email",
            extra={},
        )
        out = OAuthProvider.from_model(m)
        assert out.icon_media_id == 7
        assert out.icon_url == "/api/media/tok123"

    def test_from_model_without_icon(self) -> None:
        m = SimpleNamespace(
            id=1,
            slug="google",
            title="Google",
            enabled=True,
            script_id=5,
            script_version=None,
            icon_media_id=None,
            icon=None,
            scopes="openid email",
            extra={},
        )
        out = OAuthProvider.from_model(m)
        assert out.icon_media_id is None
        assert out.icon_url is None


class TestPublicProviderSchema:
    def test_provider_has_icon_url_field(self) -> None:
        p = Provider(slug="google", title="Google", icon_url="/api/media/tok123")
        assert p.icon_url == "/api/media/tok123"

    def test_provider_icon_url_optional(self) -> None:
        p = Provider(slug="google", title="Google")
        assert p.icon_url is None


@pytest.mark.asyncio
async def test_confirmed_guest_link_clears_attacker_password(monkeypatch):
    payload = {
        "slug": "google",
        "sub": "sub-1",
        "email": "victim@example.com",
        "email_verified": True,
        "name": "Victim",
        "picture": None,
        "raw": {},
        "account_id": 10,
    }
    vk = AsyncMock()
    vk.get = AsyncMock(side_effect=[json.dumps(payload), "123456"])
    vk.delete = AsyncMock()
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    session.scalar = AsyncMock(return_value=None)
    guest_role = SimpleNamespace(id=1, key="guest")
    user_role = SimpleNamespace(id=2, key="user")
    acc = SimpleNamespace(
        id=10,
        role=guest_role,
        pass_hash="attacker-password-hash",
        auth_session_version=1,
    )
    session.get = AsyncMock(return_value=acc)
    monkeypatch.setattr(
        "models.user.UserMngr.role_by_key",
        AsyncMock(return_value=user_role),
    )
    svc = OAuthSvc(
        session=session,
        vk=vk,
        bus=MagicMock(),
        cfg=SimpleNamespace(PUBLIC_URL="https://shop.example.test"),
        box=MagicMock(),
        sender=MagicMock(),
        settings=MagicMock(),
    )

    result = await svc.confirm_pending_link("token", "123456")

    assert result is acc
    assert acc.role is user_role
    assert acc.pass_hash is None
    assert acc.auth_session_version == 2
