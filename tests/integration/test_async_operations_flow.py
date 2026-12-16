"""Integration checks for v0.4.0 async operations, SSE hints and polling."""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import text

from conftest import uniq, wait_until

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

CALLBACK_SECRET = "test-callback-secret"


async def _auth(http, new_user):
    login, pwd, tokens = await new_user()
    return login, pwd, {"Authorization": f"Bearer {tokens['access_token']}"}


async def _wait_op(http, hdr, op_id: int, timeout: float = 30.0):
    async def _fetch():
        r = await http.get(f"/api/v1/user/operations/{op_id}", headers=hdr)
        r.raise_for_status()
        return r.json()

    return await wait_until(
        _fetch,
        lambda body: body.get("status")
        in ("succeeded", "failed", "cancelled", "review"),
        timeout=timeout,
        interval=0.25,
    )


async def _wait_admin_op(http, hdr, op_id: int, timeout: float = 30.0):
    async def _fetch():
        r = await http.get(
            f"/api/v1/admin/operations/jobs/{op_id}", headers=hdr
        )
        r.raise_for_status()
        return r.json()

    return await wait_until(
        _fetch,
        lambda body: body.get("status")
        in ("succeeded", "failed", "cancelled", "review"),
        timeout=timeout,
        interval=0.25,
    )


async def _wait_payment_url(http, hdr, pid: int, timeout: float = 30.0):
    async def _fetch():
        r = await http.get(f"/api/v1/user/purchases/{pid}", headers=hdr)
        r.raise_for_status()
        return r.json()

    return await wait_until(
        _fetch, lambda body: bool(body.get("payment_url")), timeout=timeout, interval=0.25
    )


async def _wait_order_active(http, hdr, order_id: int, timeout: float = 30.0):
    async def _fetch():
        r = await http.get(f"/api/v1/user/services/{order_id}", headers=hdr)
        r.raise_for_status()
        return r.json()

    return await wait_until(
        _fetch,
        lambda body: body.get("status") in ("active", "failed"),
        timeout=timeout,
        interval=0.25,
    )


async def test_service_renew_operation_idempotency_and_charge_once(
    http, new_user, seed, engine
):
    sid = await seed.lua_service(price="5.00")
    login, _pwd, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        await c.execute(
            text(
                "UPDATE services SET duration=3600, "
                "settings = CAST(:cfg AS JSON) WHERE id=:sid"
            ),
            {"sid": sid, "cfg": '{"allow_early_renew": true}'},
        )
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )
    r = await http.post(
        "/api/v1/user/services/create", json={"service_id": sid}, headers=hdr
    )
    assert r.status_code == 201, r.text
    usvc_id = r.json()["id"]
    await _wait_order_active(http, hdr, usvc_id)
    before = (await http.get(f"/api/v1/user/services/{usvc_id}", headers=hdr)).json()
    old_expires = before["expires_at"]
    assert old_expires

    key = uniq("renew")
    h = {**hdr, "Idempotency-Key": key}
    r1 = await http.post(
        f"/api/v1/user/services/{usvc_id}/renew", json={}, headers=h
    )
    assert r1.status_code == 202, r1.text
    op1 = r1.json()
    assert op1["kind"] == "service.renew"
    assert op1["status"] in ("pending", "processing", "succeeded")
    assert r1.headers.get("location", "").endswith(f"/operations/{op1['id']}")

    r2 = await http.post(
        f"/api/v1/user/services/{usvc_id}/renew", json={}, headers=h
    )
    assert r2.status_code == 202, r2.text
    assert r2.json()["id"] == op1["id"]

    r_conflict = await http.post(
        f"/api/v1/user/services/{usvc_id}/renew",
        json={"tier_code": "other"},
        headers=h,
    )
    assert r_conflict.status_code == 409, r_conflict.text

    done = await _wait_op(http, hdr, op1["id"])
    assert done["status"] == "succeeded", done
    assert done["result"]["order_id"] == usvc_id

    after = (await http.get(f"/api/v1/user/services/{usvc_id}", headers=hdr)).json()
    assert after["status"] == "active"
    assert after["expires_at"] != old_expires
    async with engine.begin() as c:
        balance = await c.scalar(
            text("SELECT balance FROM accounts WHERE login=:l"), {"l": login}
        )
    assert float(balance) == 90.0


async def test_service_action_operation_idempotency(http, new_user, seed, engine):
    sid = await seed.lua_service(price="5.00")
    login, _pwd, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )
    r = await http.post(
        "/api/v1/user/services/create", json={"service_id": sid}, headers=hdr
    )
    assert r.status_code == 201, r.text
    usvc_id = r.json()["id"]
    await _wait_order_active(http, hdr, usvc_id)

    h = {**hdr, "Idempotency-Key": uniq("act")}
    r1 = await http.post(
        f"/api/v1/user/services/{usvc_id}/action",
        json={"action": "freeze"},
        headers=h,
    )
    assert r1.status_code == 202, r1.text
    op = r1.json()
    assert op["kind"] == "service.action"
    r2 = await http.post(
        f"/api/v1/user/services/{usvc_id}/action",
        json={"action": "freeze"},
        headers=h,
    )
    assert r2.status_code == 202, r2.text
    assert r2.json()["id"] == op["id"]

    done = await _wait_op(http, hdr, op["id"])
    assert done["status"] == "succeeded"
    order = (await http.get(f"/api/v1/user/services/{usvc_id}", headers=hdr)).json()
    assert order["status"] == "frozen"


async def test_admin_recheck_and_refund_async_operations(
    http, new_user, seed, engine
):
    provider = await seed.pay_provider(secret=CALLBACK_SECRET)
    sid = await seed.lua_service(price="5.00")
    login, _pwd, hdr = await _auth(http, new_user)
    await seed.make_admin(login)
    r = await http.post(
        "/api/v1/user/purchases/create",
        json={"target": "service", "service_id": sid, "provider": provider},
        headers=hdr,
    )
    assert r.status_code == 201, r.text
    payment = r.json()
    pid = payment["id"]
    usvc_id = payment["user_svc_id"]
    await _wait_payment_url(http, hdr, pid)

    rc = await http.post(
        f"/api/v1/admin/purchases/{pid}/recheck", headers=hdr
    )
    assert rc.status_code == 202, rc.text
    recheck_op = rc.json()
    assert recheck_op["kind"] == "payment.recheck"
    assert rc.headers.get("location", "").endswith(f"/jobs/{recheck_op['id']}")
    recheck_done = await _wait_admin_op(http, hdr, recheck_op["id"])
    assert recheck_done["status"] == "succeeded", recheck_done
    assert recheck_done["result"]["check_result"] in ("unpaid", "failed")

    cb = await http.post(
        f"/api/v1/callback/payment/{provider}",
        json={"payment_id": pid, "success": True, "sign": CALLBACK_SECRET},
    )
    assert cb.status_code == 200, cb.text
    order = await _wait_order_active(http, hdr, usvc_id)
    assert order["status"] == "active"

    rf = await http.post(
        f"/api/v1/admin/purchases/{pid}/refund", headers=hdr
    )
    assert rf.status_code == 202, rf.text
    refund_op = rf.json()
    assert refund_op["kind"] == "payment.refund"
    assert rf.headers.get("location", "").endswith(f"/jobs/{refund_op['id']}")
    refund_done = await _wait_admin_op(http, hdr, refund_op["id"])
    assert refund_done["status"] == "succeeded", refund_done
    assert refund_done["result"]["refunded"] is True

    pay = await http.get(f"/api/v1/admin/purchases/{pid}", headers=hdr)
    assert pay.status_code == 200, pay.text
    assert pay.json()["status"] == "refunded"
    order_after = (
        await http.get(f"/api/v1/user/services/{usvc_id}", headers=hdr)
    ).json()
    assert order_after["status"] == "cancelled"

    jobs = await http.get(
        "/api/v1/admin/operations/jobs",
        params={"target_type": "payment", "target_id": pid},
        headers=hdr,
    )
    assert jobs.status_code == 200, jobs.text
    ids = {item["id"] for item in jobs.json()["items"]}
    assert {recheck_op["id"], refund_op["id"]} <= ids


async def test_idempotency_key_resolver_links_payments_orders_and_operations(
    http, new_user, seed, engine
):
    provider = await seed.pay_provider(secret=CALLBACK_SECRET)
    sid = await seed.lua_service(price="5.00")
    login, _pwd, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )

    # 1. Пополнение баланса: ключ -> payment + payment.create operation.
    topup_key = uniq("topup")
    balance_return_url = f"/profile/payments?idem={topup_key}"
    r = await http.post(
        "/api/v1/user/purchases/create",
        json={
            "amount": "10.00",
            "provider": provider,
            "target": "balance",
            "return_url": balance_return_url,
        },
        headers={**hdr, "Idempotency-Key": topup_key},
    )
    assert r.status_code == 201, r.text
    topup = r.json()
    rr = await http.get(f"/api/v1/user/idempotency/{topup_key}", headers=hdr)
    assert rr.status_code == 200, rr.text
    resolved = rr.json()
    assert resolved["payment_id"] == topup["id"]
    assert resolved["order_id"] is None
    assert resolved["operation_id"] == topup["operation_id"]
    assert resolved["target_type"] == "payment"
    assert resolved["target_id"] == topup["id"]
    assert resolved["status"] in ("pending", "processing", "succeeded")
    async with engine.begin() as c:
        stored_url = await c.scalar(
            text(
                "SELECT request_payload->>'return_url' FROM operations WHERE id=:i"
            ),
            {"i": topup["operation_id"]},
        )
    assert stored_url == balance_return_url

    # 2. Покупка услуги провайдером: ключ -> payment + связанный заказ.
    service_key = uniq("svcpay")
    service_return_url = f"/profile/order?idem={service_key}"
    r = await http.post(
        "/api/v1/user/purchases/create",
        json={
            "target": "service",
            "service_id": sid,
            "provider": provider,
            "return_url": service_return_url,
        },
        headers={**hdr, "Idempotency-Key": service_key},
    )
    assert r.status_code == 201, r.text
    svc_pay = r.json()
    assert svc_pay["user_svc_id"] is not None
    rr = await http.get(f"/api/v1/user/idempotency/{service_key}", headers=hdr)
    assert rr.status_code == 200, rr.text
    resolved = rr.json()
    assert resolved["payment_id"] == svc_pay["id"]
    assert resolved["order_id"] == svc_pay["user_svc_id"]
    assert resolved["operation_id"] == svc_pay["operation_id"]
    assert resolved["target_type"] == "payment"
    assert resolved["target_id"] == svc_pay["id"]

    # 3. Ветка переиспользования pending-счёта: новый ключ резолвится через idempotency_keys.
    reuse_key = uniq("reuse")
    r = await http.post(
        "/api/v1/user/purchases/create",
        json={
            "target": "service",
            "service_id": sid,
            "provider": provider,
        },
        headers={**hdr, "Idempotency-Key": reuse_key},
    )
    assert r.status_code == 201, r.text
    reused = r.json()
    assert reused["id"] == svc_pay["id"]
    assert reused["user_svc_id"] == svc_pay["user_svc_id"]
    rr = await http.get(f"/api/v1/user/idempotency/{reuse_key}", headers=hdr)
    assert rr.status_code == 200, rr.text
    resolved = rr.json()
    assert resolved["payment_id"] == svc_pay["id"]
    assert resolved["order_id"] == svc_pay["user_svc_id"]
    assert resolved["operation_id"] == svc_pay["operation_id"]

    # 4. Покупка с баланса: ключ -> order + service.create operation.
    balance_svc_key = uniq("svcbal")
    r = await http.post(
        "/api/v1/user/services/create",
        json={"service_id": sid},
        headers={**hdr, "Idempotency-Key": balance_svc_key},
    )
    assert r.status_code == 201, r.text
    order = r.json()
    rr = await http.get(f"/api/v1/user/idempotency/{balance_svc_key}", headers=hdr)
    assert rr.status_code == 200, rr.text
    resolved = rr.json()
    assert resolved["payment_id"] is None
    assert resolved["order_id"] == order["id"]
    assert resolved["operation_id"] == order["operation_id"]
    assert resolved["target_type"] == "user_service"
    assert resolved["target_id"] == order["id"]
    await _wait_order_active(http, hdr, order["id"])

    # 5. Действие над услугой: ключ из operations -> order + operation.
    action_key = uniq("action")
    r = await http.post(
        f"/api/v1/user/services/{order['id']}/action",
        json={"action": "freeze"},
        headers={**hdr, "Idempotency-Key": action_key},
    )
    assert r.status_code == 202, r.text
    action_op = r.json()
    rr = await http.get(f"/api/v1/user/idempotency/{action_key}", headers=hdr)
    assert rr.status_code == 200, rr.text
    resolved = rr.json()
    assert resolved["payment_id"] is None
    assert resolved["order_id"] == order["id"]
    assert resolved["operation_id"] == action_op["id"]
    assert resolved["target_type"] == "user_service"
    assert resolved["target_id"] == order["id"]

    # 6. Изоляция аккаунтов и ошибки.
    _login2, _pwd2, hdr2 = await _auth(http, new_user)
    foreign = await http.get(f"/api/v1/user/idempotency/{service_key}", headers=hdr2)
    assert foreign.status_code == 404, foreign.text
    missing = await http.get(f"/api/v1/user/idempotency/{uniq('missing')}", headers=hdr)
    assert missing.status_code == 404, missing.text
    malformed = await http.get("/api/v1/user/idempotency/short", headers=hdr)
    assert malformed.status_code == 400, malformed.text


async def test_public_guest_purchase_async_polling(http, seed):
    provider = await seed.pay_provider(secret=CALLBACK_SECRET)
    sid = await seed.lua_service(price="5.00")
    email = f"{uniq('guest')}@test.io"
    r = await http.post(
        "/api/v1/public/purchases/create",
        json={"email": email, "provider": provider, "service_id": sid},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "pending"
    assert body["operation_id"] is not None
    pid = body["payment_id"]
    usvc_id = body["user_svc_id"]
    token = body["order_token"]

    async def _public_order():
        resp = await http.get(
            f"/api/v1/public/orders/{usvc_id}", params={"token": token}
        )
        resp.raise_for_status()
        return resp.json()

    live = await wait_until(
        _public_order,
        lambda o: bool(o.get("payment_url")),
        timeout=30,
        interval=0.25,
    )
    assert live["payment_operation_id"] == body["operation_id"]

    cb = await http.post(
        f"/api/v1/callback/payment/{provider}",
        json={"payment_id": pid, "success": True, "sign": CALLBACK_SECRET},
    )
    assert cb.status_code == 200, cb.text
    delivered = await wait_until(
        _public_order,
        lambda o: o.get("status") == "active",
        timeout=30,
        interval=0.25,
    )
    assert delivered["payment_status"] == "paid"
    assert delivered["public_data"]["message"] == "hi"
    assert delivered["requires_auth"] is False


async def test_sse_stream_receives_operation_and_payment_updates(
    http, new_user, seed
):
    provider = await seed.pay_provider(secret=CALLBACK_SECRET)
    _login, _pwd, hdr = await _auth(http, new_user)

    async with http.stream(
        "GET", "/api/v1/user/events/stream", headers=hdr
    ) as response:
        assert response.status_code == 200
        lines = response.aiter_lines()

        async def _read_until(predicate, timeout=10):
            async def _next():
                async for line in lines:
                    if predicate(line):
                        return line
                raise AssertionError("stream closed")

            return await asyncio.wait_for(_next(), timeout=timeout)

        async def _next_event(timeout=20):
            async def _read():
                name = None
                data: list[str] = []
                async for line in lines:
                    if line.startswith(":"):
                        continue
                    if line == "":
                        if name is not None:
                            return name, json.loads("\n".join(data) or "null")
                        continue
                    if line.startswith("event: "):
                        name = line[7:]
                    elif line.startswith("data: "):
                        data.append(line[6:])
                raise AssertionError("stream closed")

            return await asyncio.wait_for(_read(), timeout=timeout)

        await _read_until(lambda line: line.startswith("retry:"))
        r = await http.post(
            "/api/v1/user/purchases/create",
            json={
                "amount": "10.00",
                "provider": provider,
                "target": "balance",
                "return_url": "/d",
            },
            headers=hdr,
        )
        assert r.status_code == 201, r.text
        payment = r.json()
        pid = payment["id"]
        op_id = payment["operation_id"]
        assert op_id is not None

        seen_payment: dict | None = None
        seen_operation_done = False
        for _ in range(20):
            name, data = await _next_event(timeout=20)
            if name == "payment.updated" and data.get("payment_id") == pid:
                seen_payment = data
                if data.get("operation_id") == op_id:
                    break
            if (
                name == "operation.updated"
                and data.get("operation_id") == op_id
                and data.get("status") == "succeeded"
            ):
                seen_operation_done = True
        assert seen_payment is not None
        assert seen_payment.get("operation_id") == op_id
        # Operation can finish before we subscribe; polling remains source of truth.
        if not seen_operation_done:
            op = await _wait_op(http, hdr, op_id)
            assert op["status"] == "succeeded"
