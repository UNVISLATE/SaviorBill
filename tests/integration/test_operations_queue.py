"""Интеграция: очередь операций, summary и контекст для таблицы."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from conftest import uniq

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _auth(http, new_user):
    login, _pwd, tokens = await new_user()
    return login, {"Authorization": f"Bearer {tokens['access_token']}"}


async def test_operations_summary_and_enriched_context(
    http, new_user, seed, engine
):
    sid = await seed.key_service(price="1.00", keys=1)
    login, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )
    r = await http.post(
        "/api/v1/user/services/create", json={"service_id": sid}, headers=hdr
    )
    assert r.status_code in (200, 201), r.text
    order_id = r.json()["id"]

    dedup = uniq("delivery_review")
    async with engine.begin() as c:
        await c.execute(
            text(
                "INSERT INTO admin_tasks "
                "(dedup_key, task_type, status, severity, ref_type, ref_id, payload, required_perm) "
                "VALUES (:d,'delivery_review','open','warning','user_service',:rid,"
                "CAST('{\"reason\":\"key_shortage\"}' AS JSON),'orders.action')"
            ),
            {"d": dedup, "rid": order_id},
        )
    await seed.make_admin(login)

    summary = await http.get("/api/v1/admin/operations/summary", headers=hdr)
    assert summary.status_code == 200, summary.text
    assert summary.json()["visible"] >= 1

    listing = await http.get("/api/v1/admin/operations", headers=hdr)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    task = next(item for item in body["items"] if item["ref_id"] == order_id)
    assert task["account_login"] == login
    assert task["service_id"] == sid
    assert task["service_name"] == "Key svc"
    assert task["order_id"] == order_id
    assert task["order_status"] == "active"

    async with engine.begin() as c:
        await c.execute(
            text("DELETE FROM admin_tasks WHERE dedup_key=:d"), {"d": dedup}
        )
