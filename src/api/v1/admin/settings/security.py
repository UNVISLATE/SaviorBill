from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
import valkey.asyncio as valkey

from core.config import AppConfig
from dependencies.ratelimit import (
    LimitKind,
    _burst_rule_for,
    _kind_setting_key,
    _rule_for,
)
from dependencies.auth import get_current_acc
from dependencies.rbac import require_any_perm, require_perm
from dependencies.settings import SystemSettingsMngr, get_settings_mngr
from dependencies.valkey import get_valkey_client
from models.user import UserModel
from schemas.ratelimit import RateLimitRule
from security.rbac import has_perm, reg_perm
from services.catalog_cache import invalidate_catalog_cache
from utils.public_pagination import snap_public_limit_setting

router = APIRouter()
reg_perm("settings.security.autoban.edit")
reg_perm("settings.security.catalog.edit")


def _caller_has(request: Request, acc: UserModel, perm: str) -> bool:
    app_token = getattr(request.state, "app_token", None)
    if app_token is not None:
        return has_perm(app_token.perms_tree, perm)
    if acc.role is not None and acc.role.key == "owner":
        return True
    return has_perm(acc.role.perms if acc.role else None, perm)


class AutobanSettings(BaseModel):
    enabled: bool = Field(default=True)
    threshold: int = Field(default=5, ge=1, le=100)
    window_sec: int = Field(default=60, ge=5, le=3600)
    duration_sec: int = Field(default=900, ge=60, le=86400 * 30)


class CatalogPublicSettings(BaseModel):
    enabled: bool = Field(default=True, description="Включить кэширование каталога в Valkey")
    limit_max_guest: int = Field(default=20, ge=1, le=200, description="Макс. limit для неавторизованных (по умолч. 20)")
    limit_max_auth: int = Field(default=100, ge=1, le=200, description="Макс. limit для авторизованных (по умолч. 100)")
    limit_step: int = Field(default=10, description="Квантование: строго 5 или 10")
    cache_ttl_sec: int = Field(default=3600, ge=10, le=86400)
    access_mode: Literal["public", "authenticated"] = Field(
        default="public",
        description="Доступ к каталогу: public (все) или authenticated (только авторизованные)",
    )
    guest_checkout_enabled: bool = Field(
        default=True,
        description="Гостевой чекаут; эффективен только при public доступе к каталогу",
    )
    guest_checkout_existing_user_policy: Literal[
        "allow_require_auth_to_view", "require_login"
    ] = Field(
        default="allow_require_auth_to_view",
        description="Политика гостевого чекаута при существующем подтверждённом аккаунте",
    )


class SecuritySettingsResponse(BaseModel):
    rate_limits: list[RateLimitRule]
    autoban: AutobanSettings
    catalog_public: CatalogPublicSettings


class SecuritySettingsPatch(BaseModel):
    autoban: AutobanSettings | None = None
    catalog_public: CatalogPublicSettings | None = None


@router.get(
    "",
    response_model=SecuritySettingsResponse,
    dependencies=[Depends(require_perm("settings.security.read"))],
    summary="Get unified security settings",
)
async def get_security_settings(
    request: Request,
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> SecuritySettingsResponse:
    cfg: AppConfig = request.app.state.settings

    # 1. Rate limits
    rules: list[RateLimitRule] = []
    for kind in LimitKind:
        base = _rule_for(cfg, kind)
        burst_base = _burst_rule_for(kind)
        raw = await settings.get(_kind_setting_key(kind))
        if raw is not None:
            data = json.loads(raw)
            max_hits, window = int(data["max_hits"]), int(data["window"])
            burst_hits = int(data.get("burst_hits", burst_base.max_hits))
            burst_window = int(data.get("burst_window", burst_base.window))
        else:
            max_hits, window = base.max_hits, base.window
            burst_hits, burst_window = burst_base.max_hits, burst_base.window
        rules.append(
            RateLimitRule(
                kind=kind.value,
                max_hits=max_hits,
                window=window,
                burst_hits=burst_hits,
                burst_window=burst_window,
                overridden=raw is not None,
            )
        )

    # 2. Autoban
    autoban_enabled_raw = await settings.get("security.autoban.enabled", "1")
    autoban_enabled = autoban_enabled_raw.strip().lower() in ("1", "true", "yes", "on")
    autoban_threshold = int(await settings.get("security.autoban.threshold", "5"))
    autoban_window = int(await settings.get("security.autoban.window_sec", "60"))
    autoban_duration = int(await settings.get("security.autoban.duration_sec", "900"))

    autoban = AutobanSettings(
        enabled=autoban_enabled,
        threshold=autoban_threshold,
        window_sec=autoban_window,
        duration_sec=autoban_duration,
    )

    # 3. Public catalog pagination and cache
    cache_enabled_raw = await settings.get("catalog.cache.enabled", "1")
    cache_enabled = cache_enabled_raw.strip().lower() in ("1", "true", "yes", "on")
    step_val = int(await settings.get("catalog.public.limit_step", "10"))
    guest_limit_val = int(await settings.get("catalog.limit_max_guest", "20"))
    auth_limit_val = int(await settings.get("catalog.limit_max_auth", "100"))
    ttl_val = int(await settings.get("cache.catalog.ttl_sec", "3600"))
    access_raw = await settings.get("catalog.access_mode", "public")
    access_mode = "authenticated" if str(access_raw or "").strip().lower() == "authenticated" else "public"
    guest_enabled = await settings.get_bool("shop.guest_checkout.enabled", True)
    guest_policy_raw = await settings.get(
        "shop.guest_checkout.existing_user_policy", "allow_require_auth_to_view"
    )
    guest_policy = (
        "require_login"
        if str(guest_policy_raw or "").strip() == "require_login"
        else "allow_require_auth_to_view"
    )

    catalog_public = CatalogPublicSettings(
        enabled=cache_enabled,
        limit_max_guest=guest_limit_val,
        limit_max_auth=auth_limit_val,
        limit_step=step_val if step_val in (5, 10) else 10,
        cache_ttl_sec=ttl_val,
        access_mode=access_mode,
        guest_checkout_enabled=guest_enabled,
        guest_checkout_existing_user_policy=guest_policy,
    )

    return SecuritySettingsResponse(
        rate_limits=rules,
        autoban=autoban,
        catalog_public=catalog_public,
    )


@router.put(
    "",
    response_model=SecuritySettingsResponse,
    dependencies=[
        Depends(
            require_any_perm(
                "settings.security.edit",
                "settings.security.autoban.edit",
                "settings.security.catalog.edit",
            )
        )
    ],
    summary="Update security settings",
)
async def update_security_settings(
    patch: SecuritySettingsPatch,
    request: Request,
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
    vk: valkey.Valkey = Depends(get_valkey_client),
    acc: UserModel = Depends(get_current_acc),
) -> SecuritySettingsResponse:
    if patch.autoban is not None:
        if not _caller_has(request, acc, "settings.security.autoban.edit") and not _caller_has(
            request, acc, "settings.security.edit"
        ):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "insufficient permissions: settings.security.autoban.edit",
            )
        await settings.set("security.autoban.enabled", "1" if patch.autoban.enabled else "0")
        await settings.set("security.autoban.threshold", str(patch.autoban.threshold))
        await settings.set("security.autoban.window_sec", str(patch.autoban.window_sec))
        await settings.set("security.autoban.duration_sec", str(patch.autoban.duration_sec))

    if patch.catalog_public is not None:
        if not _caller_has(request, acc, "settings.security.catalog.edit") and not _caller_has(
            request, acc, "settings.security.edit"
        ):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "insufficient permissions: settings.security.catalog.edit",
            )
        step = 5 if patch.catalog_public.limit_step == 5 else 10
        raw_guest = patch.catalog_public.limit_max_guest
        if raw_guest is None:
            raw_guest = 20
        raw_auth = patch.catalog_public.limit_max_auth if patch.catalog_public.limit_max_auth is not None else 100
        snapped_guest = snap_public_limit_setting(raw_guest, step)
        snapped_auth = snap_public_limit_setting(raw_auth, step)

        await settings.set("catalog.cache.enabled", "1" if patch.catalog_public.enabled else "0")
        await settings.set("catalog.public.limit_step", str(step))
        await settings.set("catalog.limit_max_guest", str(snapped_guest))
        await settings.set("catalog.limit_max_auth", str(snapped_auth))
        await settings.set("cache.catalog.ttl_sec", str(patch.catalog_public.cache_ttl_sec))
        fields_set = patch.catalog_public.model_fields_set
        if "access_mode" in fields_set:
            mode = (
                "authenticated"
                if patch.catalog_public.access_mode == "authenticated"
                else "public"
            )
            await settings.set("catalog.access_mode", mode)
        if "guest_checkout_enabled" in fields_set:
            await settings.set(
                "shop.guest_checkout.enabled",
                "1" if patch.catalog_public.guest_checkout_enabled else "0",
            )
        if "guest_checkout_existing_user_policy" in fields_set:
            policy = (
                "require_login"
                if patch.catalog_public.guest_checkout_existing_user_policy
                == "require_login"
                else "allow_require_auth_to_view"
            )
            await settings.set("shop.guest_checkout.existing_user_policy", policy)
        await invalidate_catalog_cache(vk)

    await settings.s.commit()
    return await get_security_settings(request, settings)


__all__ = ["router"]
