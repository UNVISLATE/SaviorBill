"""Unit-тесты пулов ключей по тарифам, stock-снимков и overlay статусов."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.v1.admin.servicekeys import build_service_stock
from api.v1.catalog import _overlay_service_stock, _static_service_dump
from enums import PriceType
from models.service_keys import (
    ServiceKeysMngr,
    key_pool_for_order,
    resolve_key_pool,
    tier_codes_for_service,
)
from schemas.service import Service, ServiceCreate, ServicePatch
from services import key_stock
from utils.datetime_utils import utc_now

pytestmark = pytest.mark.unit


def _tiered_service():
    return SimpleNamespace(
        id=11,
        slug="vpn",
        name="VPN",
        description=None,
        catalog_id=None,
        price=Decimal("100"),
        currency="RUB",
        price_type=PriceType.TIERED,
        pricing_config={
            "tiers": [
                {"code": "1m", "title": "1 месяц", "price": "100"},
                {"code": "1y", "title": "1 год", "price": "900"},
            ]
        },
        delivery="key",
        is_active=True,
        settings={},
        orders_count=0,
        attachments=[],
    )


def test_tier_codes_and_resolve_key_pool_for_fixed_and_tiered():
    fixed = SimpleNamespace(id=1, price_type=PriceType.FIXED, pricing_config={})
    assert tier_codes_for_service(fixed) == []
    assert resolve_key_pool(fixed) == ""
    assert resolve_key_pool(fixed, pool_key="") == ""
    with pytest.raises(ValueError, match="only supported for tiered"):
        resolve_key_pool(fixed, pool_key="1m")

    tiered = _tiered_service()
    assert tier_codes_for_service(tiered) == ["1m", "1y"]
    assert resolve_key_pool(tiered) is None
    assert resolve_key_pool(tiered, tier_code="1m") == "1m"
    assert resolve_key_pool(tiered, pool_key="1y") == "1y"
    with pytest.raises(ValueError, match="required"):
        resolve_key_pool(tiered, required=True)
    with pytest.raises(ValueError, match="unknown tier_code"):
        resolve_key_pool(tiered, tier_code="missing", required=True)
    with pytest.raises(ValueError, match="must match"):
        resolve_key_pool(tiered, pool_key="1m", tier_code="1y")


def test_key_pool_for_order_uses_selected_tier():
    tiered = _tiered_service()
    assert key_pool_for_order(tiered, {"tier": {"code": "1y"}}) == "1y"
    with pytest.raises(RuntimeError, match="tier_code is required"):
        key_pool_for_order(tiered, {})
    with pytest.raises(RuntimeError, match="unknown tier_code"):
        key_pool_for_order(tiered, {"tier": {"code": "nope"}})
    fixed = SimpleNamespace(id=1, price_type=PriceType.FIXED)
    assert key_pool_for_order(fixed, {}) == ""


def test_delivery_key_allowed_for_fixed_and_tiered_only():
    tiered = ServiceCreate(
        slug="tiered-keys",
        name="Tiered Keys",
        price_type=PriceType.TIERED,
        pricing_config={"tiers": [{"code": "1m", "title": "1m", "price": "100"}]},
        delivery="key",
    )
    assert tiered.delivery == "key"

    for ptype, cfg in (
        (PriceType.CUSTOM, {"min": "10", "max": "100"}),
        (
            PriceType.CONFIGURABLE,
            {
                "components": [
                    {
                        "code": "cpu",
                        "name": "CPU",
                        "type": "slider",
                        "unit_price": "10",
                        "min": 1,
                        "max": 4,
                        "default": 1,
                        "path": "cpu",
                    }
                ]
            },
        ),
    ):
        with pytest.raises(ValueError, match="only supported for price_type 'fixed' or 'tiered'"):
            ServiceCreate(
                slug=f"bad-{ptype}",
                name="Bad",
                price_type=ptype,
                pricing_config=cfg,
                delivery="key",
            )

    patch = ServicePatch(price_type=PriceType.TIERED, delivery="key")
    assert patch.delivery == "key"
    with pytest.raises(ValueError, match="only supported for price_type 'fixed' or 'tiered'"):
        ServicePatch(price_type=PriceType.CUSTOM, delivery="key")


@pytest.mark.asyncio
async def test_release_for_order_returns_affected_pools():
    keys = [
        SimpleNamespace(service_id=5, pool_key="1m", reserved_order_id=7, reserved_until=None),
        SimpleNamespace(service_id=5, pool_key="1y", reserved_order_id=7, reserved_until=None),
    ]
    session = SimpleNamespace(scalars=AsyncMock(return_value=keys), flush=AsyncMock())
    mngr = ServiceKeysMngr(session, box=MagicMock())

    affected = await mngr.release_for_order(7)

    assert affected == [(5, "1m"), (5, "1y")]
    assert all(k.reserved_order_id is None for k in keys)
    session.flush.assert_awaited_once()


def test_stock_status_and_ttl_capped_by_nearest_reservation():
    assert key_stock.stock_status(0, 5) == "out_of_stock"
    assert key_stock.stock_status(4, 5) == "low_stock"
    assert key_stock.stock_status(5, 5) == "in_stock"
    assert key_stock.admin_stock_status(4, 5) == "low"

    now = utc_now()
    assert key_stock.stock_ttl_seconds(None, 30, now=now) == 30
    assert key_stock.stock_ttl_seconds(now + timedelta(seconds=12), 30, now=now) == 12
    assert key_stock.stock_ttl_seconds(now + timedelta(seconds=120), 30, now=now) == 30
    assert key_stock.stock_ttl_seconds(now + timedelta(seconds=0.2), 30, now=now) == 1
    assert key_stock.stock_ttl_seconds(now, 30, now=now) == 1


@pytest.mark.asyncio
async def test_read_stock_cache_mget_and_stats():
    vk = AsyncMock()
    vk.mget.return_value = [b"3", None, b"bad"]
    refs = [(1, ""), (2, "1m"), (3, "1y")]

    found = await key_stock.read_stock_cache(vk, refs)

    assert found == {(1, ""): 3}
    vk.mget.assert_awaited_once_with(
        ["cache:stock:1:", "cache:stock:2:1m", "cache:stock:3:1y"]
    )
    vk.incrby.assert_any_call(key_stock.KEY_STATS_HITS, 1)
    vk.incrby.assert_any_call(key_stock.KEY_STATS_MISSES, 2)


@pytest.mark.asyncio
async def test_load_stock_availability_cache_hit_skips_sql():
    vk = AsyncMock()
    vk.mget.return_value = ["5"]
    session = AsyncMock()
    session.execute = AsyncMock()

    result = await key_stock.load_stock_availability(
        session, vk, [(1, "")], SimpleNamespace(get_int=AsyncMock(return_value=30))
    )

    assert result == {(1, ""): 5}
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_load_stock_availability_miss_loads_sql_and_writes_ttl(monkeypatch):
    now = utc_now()
    vk = AsyncMock()
    vk.mget.return_value = [None, None]
    pipe = MagicMock()
    pipe.execute = AsyncMock()
    vk.pipeline = MagicMock(return_value=pipe)
    session = AsyncMock()
    settings = SimpleNamespace(get_int=AsyncMock(return_value=30))
    nearest = now + timedelta(seconds=10)

    async def fake_counts(_session, _ids, *, now=None):  # noqa: ANN001
        return {
            (1, "1m"): {
                "available": 4,
                "used": 1,
                "total": 5,
                "nearest_reserved_until": nearest,
            }
        }

    monkeypatch.setattr(key_stock, "query_pool_counts", fake_counts)

    result = await key_stock.load_stock_availability(
        session, vk, [(1, "1m"), (1, "1y")], settings, now=now
    )

    assert result == {(1, "1m"): 4, (1, "1y"): 0}
    assert pipe.set.call_count == 2
    calls = {c.args[0]: c.kwargs for c in pipe.set.call_args_list}
    assert calls["cache:stock:1:1m"]["ex"] == 10
    assert calls["cache:stock:1:1y"]["ex"] == 30
    pipe.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalidate_stock_deletes_and_counts():
    vk = AsyncMock()
    vk.delete.return_value = 1
    assert await key_stock.invalidate_stock(vk, 7, "1m") == 1
    vk.delete.assert_awaited_once_with("cache:stock:7:1m")
    vk.incr.assert_awaited_once_with(key_stock.KEY_STATS_INVALIDATIONS)


@pytest.mark.asyncio
async def test_scheduled_invalidation_flushes_pending_batch():
    vk = AsyncMock()
    vk.delete.return_value = 1
    pending = {(1, ""), (1, "1m"), (1, "1y")}

    await key_stock._run_scheduled_invalidations(vk, pending)

    assert vk.delete.await_count == 3
    vk.incr.assert_awaited_with(key_stock.KEY_STATS_INVALIDATIONS)


def _public_service(tiered: bool = False) -> Service:
    svc = _tiered_service() if tiered else SimpleNamespace(
        id=4,
        slug="fixed",
        name="Fixed",
        description=None,
        catalog_id=None,
        price=Decimal("50"),
        currency="RUB",
        price_type=PriceType.FIXED,
        pricing_config={},
        delivery="key",
        is_active=True,
        settings={},
        orders_count=0,
        attachments=[],
    )
    return Service.from_model(svc)


def test_overlay_stock_public_fixed_and_tiered():
    fixed = _public_service(False)
    out = _overlay_service_stock(fixed, {(4, ""): 3}, threshold=5)
    assert out.stock_status == "low_stock"
    assert out.out_of_stock is False
    assert out.stock_status_by_tier == {}

    out = _overlay_service_stock(fixed, {(4, ""): 0}, threshold=5)
    assert out.stock_status == "out_of_stock"
    assert out.out_of_stock is True

    tiered = _public_service(True)
    out = _overlay_service_stock(tiered, {(11, "1m"): 2, (11, "1y"): 0}, threshold=5)
    assert out.stock_status_by_tier == {
        "1m": "low_stock",
        "1y": "out_of_stock",
    }
    assert out.stock_status == "low_stock"
    assert out.out_of_stock is False

    out_all_out = _overlay_service_stock(
        tiered, {(11, "1m"): 0, (11, "1y"): 0}, threshold=5
    )
    assert out_all_out.stock_status == "out_of_stock"
    assert out_all_out.out_of_stock is True


def test_static_dump_has_no_dynamic_stock_fields():
    svc = _overlay_service_stock(_public_service(True), {(11, "1m"): 1}, 5)
    dump = _static_service_dump(svc)
    assert "stock_status" not in dump
    assert "stock_status_by_tier" not in dump
    assert "out_of_stock" not in dump


@pytest.mark.asyncio
async def test_build_service_stock_tiered_aggregates_and_handles_missing_pools(monkeypatch):
    tiered = _tiered_service()
    session = AsyncMock()

    async def fake_counts(_session, _ids):
        return {
            (11, "1m"): {"available": 7, "used": 3, "total": 10},
            (11, "1y"): {"available": 2, "used": 1, "total": 3},
        }

    monkeypatch.setattr("api.v1.admin.servicekeys.query_pool_counts", fake_counts)

    stock = await build_service_stock(tiered, session, threshold=5)
    assert stock.price_type == "tiered"
    assert stock.available == 9
    assert stock.stock_status == "low"
    assert [p.pool_key for p in stock.pools] == ["1m", "1y"]
    assert stock.pools[1].tier_title == "1 год"

    only_1y = await build_service_stock(tiered, session, threshold=5, pool_filter="1y")
    assert only_1y.available == 2
    assert only_1y.pool_key == "1y"
    assert only_1y.stock_status == "low"
    assert [p.pool_key for p in only_1y.pools] == ["1y"]

    async def empty_counts(_session, _ids):
        return {}

    monkeypatch.setattr("api.v1.admin.servicekeys.query_pool_counts", empty_counts)
    empty = await build_service_stock(tiered, session, threshold=5)
    assert empty.available == 0
    assert empty.stock_status == "out_of_stock"
    assert all(p.out_of_stock for p in empty.pools)
