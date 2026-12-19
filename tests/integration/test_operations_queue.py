"""Интеграция: очередь операций, summary и контекст для таблицы."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from conftest import uniq, wait_until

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

    async def _order_status():
        async with engine.begin() as c:
            return await c.scalar(
                text("SELECT status FROM user_services WHERE id=:i"),
                {"i": order_id},
            )

    await wait_until(
        _order_status, lambda s: s == "active", timeout=30, interval=0.3
    )

    dedup = uniq("delivery_review")
    pay_dedup = uniq("payment_review")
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
        acc_id = (
            await c.execute(
                text("SELECT id FROM accounts WHERE login=:l"), {"l": login}
            )
        ).scalar_one()
        pay_id = (
            await c.execute(
                text(
                    "INSERT INTO payments "
                    "(account_id, provider, amount, currency, base_amount, base_currency, "
                    "status, target, external_id, paid_at, private_data) "
                    "VALUES (:aid,'testpay',12.34,'RUB',10.00,'USD',"
                    "'review','service','ext-test',now(),"
                    "CAST('{\"check_error\":\"RuntimeError: provider check failed\"}' AS JSON)) RETURNING id"
                ),
                {"aid": acc_id},
            )
        ).scalar_one()
        await c.execute(
            text(
                "INSERT INTO admin_tasks "
                "(dedup_key, task_type, status, severity, ref_type, ref_id, payload, required_perm) "
                "VALUES (:d,'payment_review','open','critical','payment',:pid,"
                "CAST('{\"reason\":\"recheck_exhausted\"}' AS JSON),'purchases.review')"
            ),
            {"d": pay_dedup, "pid": pay_id},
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

    payment_task = next(item for item in body["items"] if item["ref_id"] == pay_id)
    assert payment_task["payment_provider"] == "testpay"
    assert payment_task["payment_target"] == "service"
    assert payment_task["payment_paid_at"] is not None
    assert payment_task["payment_base_amount"] == "10.00"
    assert payment_task["payment_base_currency"] == "USD"
    assert payment_task["payment_external_id"] == "ext-test"
    assert payment_task["payment_provider_refund_available"] is False
    assert payment_task["payment_balance_refund_available"] is True
    assert payment_task["payment_check_available"] is False
    assert payment_task["last_error"] == "RuntimeError: provider check failed"

    async with engine.begin() as c:
        await c.execute(
            text("DELETE FROM admin_tasks WHERE dedup_key IN (:d, :pd)"),
            {"d": dedup, "pd": pay_dedup},
        )
        await c.execute(text("DELETE FROM payments WHERE id=:pid"), {"pid": pay_id})
