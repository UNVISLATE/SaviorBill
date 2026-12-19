"""Integration: tiered key pools, catalog stock overlay and Valkey stock snapshots."""

from __future__ import annotations

import pytest
import valkey.asyncio as valkey

from conftest import uniq

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _admin_headers(http, new_user, seed) -> dict[str, str]:
    login, pwd, _tokens = await new_user()
    await seed.make_admin(login)
    r = await http.post("/api/v1/auth/login", json={"login": login, "password": pwd})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_tiered_key_pools_stock_overlay_and_invalidation(
    http, new_user, seed, cfg
):
    hdr = await _admin_headers(http, new_user, seed)
    tiers = [
        {"code": "1m", "title": "1 month", "price": "100.00", "duration_seconds": 2592000},
        {"code": "1y", "title": "1 year", "price": "900.00", "duration_seconds": 31536000},
    ]
    created = await http.post(
        "/api/v1/admin/services",
        json={
            "slug": uniq("tiered_keys"),
            "name": "Tiered keys",
            "price_type": "tiered",
            "pricing_config": {"tiers": tiers},
            "delivery": "key",
        },
        headers=hdr,
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]

    # Both tariff pools exist immediately, even before any keys are imported.
    stock0 = await http.get(f"/api/v1/admin/services/{sid}/keys/stock", headers=hdr)
    assert stock0.status_code == 200, stock0.text
    body0 = stock0.json()
    assert body0["price_type"] == "tiered"
    assert [p["pool_key"] for p in body0["pools"]] == ["1m", "1y"]
    assert all(p["out_of_stock"] for p in body0["pools"])
    assert body0["out_of_stock"] is True

    # Import requires an explicit valid tariff pool.
    missing_pool = await http.post(
        f"/api/v1/admin/services/{sid}/keys/import",
        json={"values": ["K-1"]},
        headers=hdr,
    )
    assert missing_pool.status_code == 400, missing_pool.text
    bad_pool = await http.post(
        f"/api/v1/admin/services/{sid}/keys/import",
        json={"values": ["K-1"], "tier_code": "nope"},
        headers=hdr,
    )
    assert bad_pool.status_code == 400, bad_pool.text

    imp_1m = await http.post(
        f"/api/v1/admin/services/{sid}/keys/import",
        json={"values": [f"1M-{i}" for i in range(6)], "tier_code": "1m"},
        headers=hdr,
    )
    assert imp_1m.status_code == 201, imp_1m.text
    assert imp_1m.json()["added"] == 6
    assert all(k["pool_key"] == "1m" for k in imp_1m.json()["keys"])

    # Public detail overlays per-tier statuses; no key counts are exposed.
    detail = await http.get(f"/api/v1/catalog/services/{sid}")
    assert detail.status_code == 200, detail.text
    data = detail.json()
    assert data["stock_status_by_tier"] == {
        "1m": "in_stock",
        "1y": "out_of_stock",
    }
    assert data["stock_status"] == "low_stock"
    assert data["out_of_stock"] is False
    assert "available" not in data and "available_keys" not in data

    vk = valkey.from_url(cfg.valkey_url, decode_responses=True)
    try:
        assert await vk.get(f"cache:stock:{sid}:1m") == "6"
        ttl = await vk.ttl(f"cache:stock:{sid}:1m")
        assert 0 < ttl <= 30
        assert await vk.get(f"cache:stock:{sid}:1y") == "0"

        # Repeated reads hit the stock snapshot instead of recomputing SQL.
        hits_before = int(await vk.get("cache:stats:hits") or 0)
        detail2 = await http.get(f"/api/v1/catalog/services/{sid}")
        assert detail2.status_code == 200, detail2.text
        assert int(await vk.get("cache:stats:hits") or 0) >= hits_before + 2

        # A tier-specific import invalidates only its snapshot, post-commit.
        imp_1y = await http.post(
            f"/api/v1/admin/services/{sid}/keys/import",
            json={"values": ["1Y-1", "1Y-2"], "pool_key": "1y"},
            headers=hdr,
        )
        assert imp_1y.status_code == 201, imp_1y.text
        assert all(k["pool_key"] == "1y" for k in imp_1y.json()["keys"])
        assert await vk.get(f"cache:stock:{sid}:1y") is None
        assert await vk.get(f"cache:stock:{sid}:1m") is not None

        detail3 = await http.get(f"/api/v1/catalog/services/{sid}")
        assert detail3.status_code == 200, detail3.text
        assert detail3.json()["stock_status_by_tier"] == {
            "1m": "in_stock",
            "1y": "low_stock",
        }
        assert await vk.get(f"cache:stock:{sid}:1y") == "2"

        # Keys journal filters by pool and returns pool_key.
        journal = await http.get(
            f"/api/v1/admin/services/{sid}/keys",
            params={"tier_code": "1y"},
            headers=hdr,
        )
        assert journal.status_code == 200, journal.text
        assert journal.json()["total"] == 2
        assert {k["pool_key"] for k in journal.json()["items"]} == {"1y"}

        # Deleting a key from the pool invalidates its snapshot too.
        key_id = journal.json()["items"][0]["id"]
        deleted = await http.delete(
            f"/api/v1/admin/services/{sid}/keys/{key_id}", headers=hdr
        )
        assert deleted.status_code == 204, deleted.text
        assert await vk.get(f"cache:stock:{sid}:1y") is None

        # Overview aggregates pools and reports per-pool details.
        overview = await http.get(
            "/api/v1/admin/service-keys/overview", headers=hdr
        )
        assert overview.status_code == 200, overview.text
        item = next(i for i in overview.json()["items"] if i["service_id"] == sid)
        by_pool = {p["pool_key"]: p for p in item["pools"]}
        assert by_pool["1m"]["available"] == 6
        assert by_pool["1y"]["available"] == 1
        assert item["available_keys"] == 7
    finally:
        await vk.aclose()

    # Fixed key service still works with the default ("" / "Базовый") pool.
    fixed = await http.post(
        "/api/v1/admin/services",
        json={
            "slug": uniq("fixed_keys"),
            "name": "Fixed keys",
            "price": "50.00",
            "price_type": "fixed",
            "delivery": "key",
        },
        headers=hdr,
    )
    assert fixed.status_code == 201, fixed.text
    fid = fixed.json()["id"]
    pub0 = await http.get(f"/api/v1/catalog/services/{fid}")
    assert pub0.status_code == 200, pub0.text
    assert pub0.json()["stock_status"] == "out_of_stock"
    assert pub0.json()["out_of_stock"] is True
    assert pub0.json()["stock_status_by_tier"] == {}

    imp_fixed = await http.post(
        f"/api/v1/admin/services/{fid}/keys/import",
        json={"values": ["FIXED-1"]},
        headers=hdr,
    )
    assert imp_fixed.status_code == 201, imp_fixed.text
    assert imp_fixed.json()["keys"][0]["pool_key"] == ""
    pub1 = await http.get(f"/api/v1/catalog/services/{fid}")
    assert pub1.status_code == 200, pub1.text
    assert pub1.json()["stock_status"] == "low_stock"
    assert pub1.json()["out_of_stock"] is False
