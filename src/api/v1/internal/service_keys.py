"""Внутренний API импорта ключей от LuaWorker."""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
import valkey.asyncio as valkey
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from core.config import AppConfig
from dependencies.catalog import ServiceKeysMngr, get_servicekeys_mngr
from dependencies.valkey import get_valkey_client
from enums import Delivery
from models.service import ServiceModel
from models.service_keys import ServiceKeysModel, resolve_key_pool
from services.key_stock import invalidate_stock

router = APIRouter(prefix="/service-keys")


async def require_lua_token(
    request: Request,
    authorization: str | None = Header(default=None),
) -> None:
    cfg: AppConfig = request.app.state.settings
    expected = cfg.LUA_SERVICE_TOKEN
    if not expected:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "LUA_SERVICE_TOKEN не настроен на сервере"
        )
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "требуется заголовок Authorization: Bearer <token>"
        )
    token = authorization[7:].strip()
    if not hmac.compare_digest(token, expected):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "неверный служебный токен")


class LuaKeysImportIn(BaseModel):
    service: str | int = Field(description="ID услуги или её slug")
    keys: list[str] = Field(min_length=1, description="Список ключей для импорта")
    pool_key: str | None = Field(default=None, max_length=64, description="Пул ключей")
    tier_code: str | None = Field(default=None, max_length=64, description="Код тарифа")


class LuaKeysImportOut(BaseModel):
    ok: bool
    imported: int
    duplicates: int
    available_total: int
    pool_key: str = ""


@router.post(
    "/import",
    response_model=LuaKeysImportOut,
    dependencies=[Depends(require_lua_token)],
    summary="Импортировать ключи услуги из Lua-скрипта",
)
async def import_keys_internal(
    body: LuaKeysImportIn,
    mngr: ServiceKeysMngr = Depends(get_servicekeys_mngr),
    vk: valkey.Valkey = Depends(get_valkey_client),
) -> LuaKeysImportOut:
    target = body.service
    service: ServiceModel | None = None
    if isinstance(target, int) or (isinstance(target, str) and target.isdigit()):
        service = await mngr.s.get(ServiceModel, int(target))
    else:
        service = await mngr.s.scalar(
            select(ServiceModel).where(ServiceModel.slug == str(target))
        )

    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"услуга '{target}' не найдена")

    if service.delivery != Delivery.KEY:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"услуга '{service.name}' имеет способ выдачи '{service.delivery}', а не ключи",
        )

    try:
        pool = resolve_key_pool(
            service, body.pool_key, body.tier_code, required=True
        ) or ""
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    if pool:
        created, skipped = await mngr.create_batch(service.id, body.keys, pool_key=pool)
    else:
        created, skipped = await mngr.create_batch(service.id, body.keys)
    await mngr.s.commit()
    await invalidate_stock(vk, service.id, pool)

    avail = await mngr.s.scalar(
        select(func.count(ServiceKeysModel.id)).where(
            ServiceKeysModel.service_id == service.id,
            ServiceKeysModel.is_used.is_(False),
        )
    )

    return LuaKeysImportOut(
        ok=True,
        imported=len(created),
        duplicates=skipped,
        available_total=int(avail or 0),
        pool_key=pool,
    )


__all__ = ["router"]
