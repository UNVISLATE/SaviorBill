"""Интеграция: резерв промокода под pending-заказ и его TTL-освобождение."""

from __future__ import annotations

import valkey.asyncio as valkey
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from services.billing_executor import BillingExecutor

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _auth(http, new_user):
    login, _pwd, tokens = await new_user()
    return login, {"Authorization": f"Bearer {tokens['access_token']}"}


async def test_promo_reserved_until_payment_and_released_by_ttl(
    http, new_user, seed, engine, cfg
):
    sid = await seed.key_service(price="100.00", keys=1)
    provider = await seed.pay_provider()
    code = await seed.discount_promo(sid, max_uses=1)

    _login, hdr = await _auth(http, new_user)
    payload = {
        "target": "service",
        "service_id": sid,
        "provider": provider,
        "promocode": code,
    }
    r = await http.post("/api/v1/user/purchases/create", json=payload, headers=hdr)
    assert r.status_code in (200, 201), r.text
    order_id = r.json()["user_svc_id"]

    async with engine.begin() as c:
        reservation = (
            await c.execute(
                text(
                    "SELECT promocode_id, order_id FROM promo_reservations "
                    "WHERE order_id=:o"
                ),
                {"o": order_id},
            )
        ).one()
        used = await c.scalar(
            text(
                "SELECT used_count FROM promocodes WHERE code=:c"
            ),
            {"c": code},
        )
    assert reservation.order_id == order_id
    assert used == 1

    # Второй пользователь не может занять уже зарезервированную квоту.
    _login2, hdr2 = await _auth(http, new_user)
    r2 = await http.post("/api/v1/user/purchases/create", json=payload, headers=hdr2)
    assert r2.status_code == 409, r2.text

    # Истекаем резерв и освобождаем его тем же executor'ом, что и scheduler.
    async with engine.begin() as c:
        reservation_id = await c.scalar(
            text(
                "UPDATE promo_reservations SET expires_at=now() - interval '1 second' "
                "WHERE order_id=:o RETURNING id"
            ),
            {"o": order_id},
        )

    vk = valkey.from_url(cfg.valkey_url, decode_responses=True)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sm() as session:
            await BillingExecutor(vk, cfg).exec_promo_expire(session, reservation_id)
            await session.commit()
    finally:
        await vk.aclose()

    async with engine.begin() as c:
        left = await c.scalar(
            text("SELECT count(*) FROM promo_reservations WHERE order_id=:o"),
            {"o": order_id},
        )
        used = await c.scalar(
            text("SELECT used_count FROM promocodes WHERE code=:c"), {"c": code}
        )
    assert left == 0
    assert used == 0

    # После истечения квоту может занять другой пользователь.
    r3 = await http.post("/api/v1/user/purchases/create", json=payload, headers=hdr2)
    assert r3.status_code in (200, 201), r3.text
