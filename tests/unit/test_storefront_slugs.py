"""Unit tests for global storefront slug helpers and migrations."""

from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from models.service import ServiceMngr
from models.service_catalogs import ServiceCatalogsMngr
from schemas.catalog import CatalogPatch
from schemas.service import ServicePatch

pytestmark = pytest.mark.unit


def _migration_module():
    path = (
        Path(__file__).resolve().parents[2]
        / "migrations"
        / "versions"
        / "0013_storefront_slugs.py"
    )
    spec = importlib.util.spec_from_file_location("m0013_storefront_slugs", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fake_bind(rows):
    result = MagicMock()
    result.all.return_value = rows
    bind = MagicMock()
    bind.execute.return_value = result
    return bind


def test_migration_reports_existing_slug_conflicts():
    mod = _migration_module()
    bind = _fake_bind(
        [SimpleNamespace(slug="test", catalog_id=1, service_id=7)]
    )
    with pytest.raises(RuntimeError) as exc:
        mod._ensure_no_slug_conflicts(bind)
    msg = str(exc.value)
    assert "test" in msg
    assert "catalog id=1" in msg and "service id=7" in msg
    assert "rename one side manually" in msg


def test_migration_allows_clean_slug_set():
    mod = _migration_module()
    mod._ensure_no_slug_conflicts(_fake_bind([]))


def test_patch_schemas_accept_slug():
    assert CatalogPatch(slug="new-cat").slug == "new-cat"
    assert ServicePatch(slug="new-svc").slug == "new-svc"


def _catalog_session(*scalar_results):
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=list(scalar_results))
    session.flush = AsyncMock()
    session.rollback = AsyncMock()
    session.add = MagicMock()
    return session


def _service_data(slug: str) -> dict:
    return {
        "slug": slug,
        "name": "Service",
        "description": None,
        "catalog_id": None,
        "price": Decimal("10.00"),
        "currency": "RUB",
        "price_type": "fixed",
        "pricing_config": {},
        "delivery": "key",
        "lua_script_id": None,
        "lua_script_version": None,
        "params": {},
        "settings": {},
        "is_active": True,
    }


@pytest.mark.asyncio
async def test_catalog_create_rejects_slug_taken_by_catalog():
    session = _catalog_session(5)
    mngr = ServiceCatalogsMngr(session)
    with pytest.raises(HTTPException) as exc:
        await mngr.create({"name": "Cat", "slug": "shared"})
    assert exc.value.status_code == 409
    assert "catalog" in exc.value.detail


@pytest.mark.asyncio
async def test_catalog_create_rejects_slug_taken_by_service():
    session = _catalog_session(None, 11)
    mngr = ServiceCatalogsMngr(session)
    with pytest.raises(HTTPException) as exc:
        await mngr.create({"name": "Cat", "slug": "shared"})
    assert exc.value.status_code == 409
    assert "service" in exc.value.detail


@pytest.mark.asyncio
async def test_catalog_update_rejects_slug_taken_by_service():
    cat = SimpleNamespace(id=3, slug="old", parent_id=None)
    session = MagicMock()
    session.get = AsyncMock(return_value=cat)
    session.scalar = AsyncMock(side_effect=[None, 9])
    session.flush = AsyncMock()
    session.rollback = AsyncMock()
    mngr = ServiceCatalogsMngr(session)
    with pytest.raises(HTTPException) as exc:
        await mngr.update(3, {"slug": "shared"})
    assert exc.value.status_code == 409
    assert "service" in exc.value.detail


@pytest.mark.asyncio
async def test_catalog_update_same_slug_is_allowed():
    cat = SimpleNamespace(id=3, slug="same", parent_id=None)
    session = MagicMock()
    session.get = AsyncMock(return_value=cat)
    session.scalar = AsyncMock()
    session.flush = AsyncMock()
    session.rollback = AsyncMock()
    mngr = ServiceCatalogsMngr(session)
    result = await mngr.update(3, {"slug": "same", "name": "Renamed"})
    assert result.name == "Renamed"
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_service_create_rejects_slug_taken_by_catalog():
    session = _catalog_session(None, 4)
    mngr = ServiceMngr(session)
    with pytest.raises(HTTPException) as exc:
        await mngr.create(_service_data("shared"))
    assert exc.value.status_code == 409
    assert "catalog" in exc.value.detail


@pytest.mark.asyncio
async def test_service_create_rejects_slug_taken_by_service():
    session = _catalog_session(12)
    mngr = ServiceMngr(session)
    with pytest.raises(HTTPException) as exc:
        await mngr.create(_service_data("shared"))
    assert exc.value.status_code == 409
    assert "service" in exc.value.detail


@pytest.mark.asyncio
async def test_service_update_rejects_slug_taken_by_catalog():
    svc = SimpleNamespace(
        id=8,
        slug="old",
        catalog_id=None,
        delivery="key",
        lua_script_id=None,
        lua_script_version=None,
        settings={},
        is_active=True,
        price_type="fixed",
        pricing_config={},
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=svc)
    session.scalar = AsyncMock(side_effect=[None, 6])
    session.flush = AsyncMock()
    session.rollback = AsyncMock()
    mngr = ServiceMngr(session)
    with pytest.raises(HTTPException) as exc:
        await mngr.update(8, {"slug": "shared"})
    assert exc.value.status_code == 409
    assert "catalog" in exc.value.detail
