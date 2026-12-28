"""Tests for catalog access mode and guest checkout hierarchy."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from services.catalog_access import (
    MODE_AUTHENTICATED,
    MODE_PUBLIC,
    get_catalog_access_mode,
    is_guest_checkout_effective,
    normalize_catalog_access_mode,
    require_catalog_access,
)

pytestmark = pytest.mark.unit


def _settings(**values):
    data = dict(values)

    async def _get(key, default=None):
        return data.get(key, default)

    async def _get_bool(key, default=False):
        raw = data.get(key)
        if raw is None:
            return default
        return str(raw).strip().lower() in ("1", "true", "yes", "on")

    return SimpleNamespace(get=AsyncMock(side_effect=_get), get_bool=AsyncMock(side_effect=_get_bool))


def test_normalize_catalog_access_mode_defaults_to_public():
    assert normalize_catalog_access_mode(None) == MODE_PUBLIC
    assert normalize_catalog_access_mode("AUTHENTICATED") == MODE_AUTHENTICATED
    assert normalize_catalog_access_mode("other") == MODE_PUBLIC


@pytest.mark.asyncio
async def test_require_catalog_access_allows_guest_when_public():
    await require_catalog_access(None, _settings())


@pytest.mark.asyncio
async def test_require_catalog_access_rejects_guest_when_authenticated():
    with pytest.raises(HTTPException) as exc:
        await require_catalog_access(
            None, _settings(**{"catalog.access_mode": "authenticated"})
        )
    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == "auth_required"


@pytest.mark.asyncio
async def test_require_catalog_access_allows_authenticated_user():
    acc = SimpleNamespace(id=1)
    await require_catalog_access(
        acc, _settings(**{"catalog.access_mode": "authenticated"})
    )


@pytest.mark.asyncio
async def test_guest_checkout_is_effective_only_when_catalog_public():
    settings = _settings(
        **{
            "catalog.access_mode": "authenticated",
            "shop.guest_checkout.enabled": "1",
        }
    )
    assert await get_catalog_access_mode(settings) == MODE_AUTHENTICATED
    assert await is_guest_checkout_effective(settings) is False

    settings = _settings(**{"shop.guest_checkout.enabled": "1"})
    assert await is_guest_checkout_effective(settings) is True

    settings = _settings(**{"shop.guest_checkout.enabled": "0"})
    assert await is_guest_checkout_effective(settings) is False
