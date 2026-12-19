"""Integration: админская ручная выдача с опциями прайсинга и серверный quote."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import text

from conftest import uniq

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _admin_headers(http, new_user, seed) -> dict[str, str]:
    login, pwd, _tokens = await new_user()
    await seed.make_admin(login)
    r = await http.post("/api/v1/auth/login", json={"login": login, "password": pwd})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _user_and_account(http, new_user, engine) -> tuple[dict[str, str], int]:
    login, _pwd, tokens = await new_user()
    r = await http.post("/api/v1/auth/login", json={"login": login, "password": "secret123"})
    assert r.status_code == 200, r.text
    hdr = {"Authorization": f"Bearer {r.json()['access_token']}"}
    async with engine.begin() as c:
        acc_id = await c.scalar(
            text("SELECT id FROM accounts WHERE login=:l"), {"l": login}
        )
    return hdr, int(acc_id)


async def _lua_script_id(engine) -> int:
    async with engine.begin() as c:
        return int(
            await c.scalar(
                text(
                    "INSERT INTO lua_scripts (slug,name,kind,filename,is_active,actions) "
                    "VALUES (:slug,'Grant demo','service','services/demo_service.lua',"
                    "true,'[\"create\",\"renew\",\"stop\",\"delete\",\"freeze\"]') RETURNING id"
                ),
                {"slug": uniq("grant_demo")},
            )
        )


async def _create_service(http, hdr, script_id: int, **overrides) -> int:
    payload = {
        "slug": uniq("grant_svc"),
        "name": "Grant service",
        "price": "100.00",
        "currency": "RUB",
        "price_type": "fixed",
        "delivery": "lua",
        "lua_script_id": script_id,
        "actions": ["create", "freeze", "stop"],
    }
    payload.update(overrides)
    r = await http.post("/api/v1/admin/services", json=payload, headers=hdr)
    assert r.status_code == 201, r.text
    return int(r.json()["id"])


async def test_admin_grant_quote_and_all_pricing_types(http, new_user, seed, engine):
    admin = await _admin_headers(http, new_user, seed)
    _user_hdr, account_id = await _user_and_account(http, new_user, engine)
    script_id = await _lua_script_id(engine)

    # Fixed: quote + grant with and without charging.
    fixed_id = await _create_service(http, admin, script_id, price="10.00")
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE id=:id"), {"id": account_id}
        )
    q = await http.post(
        "/api/v1/admin/orders/quote",
        json={"service_id": fixed_id},
        headers=admin,
    )
    assert q.status_code == 200, q.text
    assert Decimal(q.json()["price"]) == Decimal("10")

    g_free = await http.post(
        "/api/v1/admin/orders/grant",
        json={"account_id": account_id, "service_id": fixed_id, "charge": False},
        headers=admin,
    )
    assert g_free.status_code == 201, g_free.text
    async with engine.begin() as c:
        bal = await c.scalar(
            text("SELECT balance FROM accounts WHERE id=:id"), {"id": account_id}
        )
    assert float(bal) == 100.0

    g_charge = await http.post(
        "/api/v1/admin/orders/grant",
        json={"account_id": account_id, "service_id": fixed_id, "charge": True},
        headers=admin,
    )
    assert g_charge.status_code == 201, g_charge.text
    async with engine.begin() as c:
        bal = await c.scalar(
            text("SELECT balance FROM accounts WHERE id=:id"), {"id": account_id}
        )
    assert float(bal) == 90.0

    # Custom: amount, markup, required form with regex.
    custom_id = await _create_service(
        http,
        admin,
        script_id,
        price_type="custom",
        pricing_config={
            "min": "50",
            "max": "500",
            "step": "10",
            "markup_percent": "5",
            "form": [
                {
                    "key": "steam_login",
                    "label": "Steam login",
                    "type": "text",
                    "required": True,
                    "regex": "^[a-z0-9_]+$",
                    "regex_error": "bad steam login",
                }
            ],
        },
    )
    q = await http.post(
        "/api/v1/admin/orders/quote",
        json={
            "service_id": custom_id,
            "custom_amount": "100",
            "form": {"steam_login": "player_1"},
        },
        headers=admin,
    )
    assert q.status_code == 200, q.text
    assert Decimal(q.json()["price"]) == Decimal("105")

    bad_req = await http.post(
        "/api/v1/admin/orders/grant",
        json={
            "account_id": account_id,
            "service_id": custom_id,
            "custom_amount": "55",
            "form": {"steam_login": "player_1"},
        },
        headers=admin,
    )
    assert bad_req.status_code == 400, bad_req.text  # step violation
    bad_form = await http.post(
        "/api/v1/admin/orders/grant",
        json={"account_id": account_id, "service_id": custom_id, "custom_amount": "60"},
        headers=admin,
    )
    assert bad_form.status_code == 400, bad_form.text
    bad_regex = await http.post(
        "/api/v1/admin/orders/quote",
        json={
            "service_id": custom_id,
            "custom_amount": "60",
            "form": {"steam_login": "BAD LOGIN"},
        },
        headers=admin,
    )
    assert bad_regex.status_code == 400, bad_regex.text

    g_custom = await http.post(
        "/api/v1/admin/orders/grant",
        json={
            "account_id": account_id,
            "service_id": custom_id,
            "custom_amount": "100",
            "form": {"steam_login": "player_1"},
            "charge": False,
        },
        headers=admin,
    )
    assert g_custom.status_code == 201, g_custom.text
    async with engine.begin() as c:
        cfg = await c.scalar(
            text("SELECT order_config FROM user_services WHERE id=:id"),
            {"id": int(g_custom.json()["id"])},
        )
    assert cfg["nominal_amount"] == "100"
    assert cfg["form"] == {"steam_login": "player_1"}

    # Tiered: selected tier passed through to order_config.
    tiered_id = await _create_service(
        http,
        admin,
        script_id,
        price_type="tiered",
        pricing_config={
            "tiers": [
                {"code": "basic", "title": "Basic", "price": "100", "duration_seconds": 3600},
                {"code": "pro", "title": "Pro", "price": "250", "duration_seconds": 7200},
            ]
        },
    )
    q = await http.post(
        "/api/v1/admin/orders/quote",
        json={"service_id": tiered_id, "tier_code": "pro"},
        headers=admin,
    )
    assert q.status_code == 200, q.text
    assert Decimal(q.json()["price"]) == Decimal("250")
    no_tier = await http.post(
        "/api/v1/admin/orders/quote",
        json={"service_id": tiered_id},
        headers=admin,
    )
    assert no_tier.status_code == 400
    g_tier = await http.post(
        "/api/v1/admin/orders/grant",
        json={
            "account_id": account_id,
            "service_id": tiered_id,
            "tier_code": "pro",
            "charge": False,
        },
        headers=admin,
    )
    assert g_tier.status_code == 201, g_tier.text
    async with engine.begin() as c:
        cfg = await c.scalar(
            text("SELECT order_config FROM user_services WHERE id=:id"),
            {"id": int(g_tier.json()["id"])},
        )
    assert cfg["tier"]["code"] == "pro"

    # Configurable: component values are resolved into price.
    conf_id = await _create_service(
        http,
        admin,
        script_id,
        price="100.00",
        price_type="configurable",
        pricing_config={
            "components": [
                {
                    "code": "cpu",
                    "name": "CPU",
                    "type": "slider",
                    "unit": "vCPU",
                    "unit_price": "10",
                    "min": 1,
                    "max": 4,
                    "step": 1,
                    "default": 1,
                    "path": "cpu",
                }
            ]
        },
    )
    q = await http.post(
        "/api/v1/admin/orders/quote",
        json={"service_id": conf_id, "components": {"cpu": 3}},
        headers=admin,
    )
    assert q.status_code == 200, q.text
    assert Decimal(q.json()["price"]) == Decimal("130")
    bad_comp = await http.post(
        "/api/v1/admin/orders/quote",
        json={"service_id": conf_id, "components": {"cpu": 99}},
        headers=admin,
    )
    assert bad_comp.status_code == 400
    g_conf = await http.post(
        "/api/v1/admin/orders/grant",
        json={
            "account_id": account_id,
            "service_id": conf_id,
            "components": {"cpu": 3},
            "charge": False,
        },
        headers=admin,
    )
    assert g_conf.status_code == 201, g_conf.text
    async with engine.begin() as c:
        price = await c.scalar(
            text("SELECT price FROM user_services WHERE id=:id"),
            {"id": int(g_conf.json()["id"])},
        )
    assert Decimal(str(price)) == Decimal("130")
