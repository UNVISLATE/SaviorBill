"""Catalog access mode and guest checkout hierarchy helpers."""

from __future__ import annotations

from fastapi import HTTPException, status

CATALOG_ACCESS_MODE_KEY = "catalog.access_mode"
MODE_PUBLIC = "public"
MODE_AUTHENTICATED = "authenticated"


def normalize_catalog_access_mode(raw: str | None) -> str:
    return (
        MODE_AUTHENTICATED
        if str(raw or "").strip().lower() == MODE_AUTHENTICATED
        else MODE_PUBLIC
    )


async def get_catalog_access_mode(settings) -> str:  # noqa: ANN001
    if settings is None or not hasattr(settings, "get"):
        return MODE_PUBLIC
    raw = await settings.get(CATALOG_ACCESS_MODE_KEY, MODE_PUBLIC)
    return normalize_catalog_access_mode(raw)


async def is_catalog_public(settings) -> bool:  # noqa: ANN001
    return await get_catalog_access_mode(settings) == MODE_PUBLIC


async def require_catalog_access(acc, settings) -> None:  # noqa: ANN001
    """Require an authenticated session when the catalog is auth-only."""
    mode = await get_catalog_access_mode(settings)
    if mode != MODE_AUTHENTICATED:
        return
    if acc is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "auth_required",
                "message": "Authentication is required to access the catalog",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )


async def is_guest_checkout_effective(settings) -> bool:  # noqa: ANN001
    """Guest checkout is a child of the catalog: disabled when catalog is closed."""
    if not await is_catalog_public(settings):
        return False
    return await settings.get_bool("shop.guest_checkout.enabled", True)


__all__ = [
    "CATALOG_ACCESS_MODE_KEY",
    "MODE_PUBLIC",
    "MODE_AUTHENTICATED",
    "normalize_catalog_access_mode",
    "get_catalog_access_mode",
    "is_catalog_public",
    "require_catalog_access",
    "is_guest_checkout_effective",
]
