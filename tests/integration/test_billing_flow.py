"""Интеграционные тесты биллинга: каталог, заказы, доставка, платежи, колбэк."""

import asyncio
import json
from datetime import timedelta

import pytest
import valkey.asyncio as valkey
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from conftest import uniq, wait_until
from models.scheduled_tasks import ScheduledTaskModel
from services.account_events import publish_account_event
from services.scheduler_outbox import ScheduledTasksMngr
from utils.datetime_utils import utc_now

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

CALLBACK_SECRET = "test-callback-secret"


async def _auth(http, new_user):
    login, pwd, tokens = await new_user()
    return login, {"Authorization": f"Bearer {tokens['access_token']}"}


async def _wait_order_active(http, hdr, usvc_id: int, timeout: float = 30.0):
    async def _fetch():
        r = await http.get(f"/api/v1/user/services/{usvc_id}", headers=hdr)
        r.raise_for_status()
        return r.json()

    return await wait_until(
        _fetch,
        lambda body: body.get("status") in ("active", "failed"),
        timeout=timeout,
        interval=0.3,
    )


async def _wait_operation_terminal(
    http, hdr, operation_id: int, timeout: float = 30.0
):
    async def _fetch():
        r = await http.get(f"/api/v1/user/operations/{operation_id}", headers=hdr)
        r.raise_for_status()
        return r.json()

    return await wait_until(
        _fetch,
        lambda body: body.get("status")
        in ("succeeded", "failed", "cancelled", "review"),
        timeout=timeout,
        interval=0.25,
    )


async def _wait_payment_url(http, hdr, payment_id: int, timeout: float = 30.0):
    async def _fetch():
        r = await http.get(f"/api/v1/user/purchases/{payment_id}", headers=hdr)
        r.raise_for_status()
        return r.json()

    return await wait_until(
        _fetch,
        lambda body: bool(body.get("payment_url")),
        timeout=timeout,
        interval=0.25,
    )


async def test_catalog_lists_seeded_service(http, seed):
    sid = await seed.key_service()
    r = await http.get("/api/v1/catalog/services")
    assert r.status_code == 200, r.text
    assert isinstance(r.json()["items"], list)

    r_detail = await http.get(f"/api/v1/catalog/services/{sid}")
    assert r_detail.status_code == 200, r_detail.text
    assert r_detail.json()["id"] == sid


async def test_catalog_slug_lookup_and_nested_children_filter(http, engine):
    root_slug = uniq("cat_root")
    child_slug = uniq("cat_child")
    deep_slug = uniq("cat_deep")
    svc_root_slug = uniq("svc_root")
    svc_child_slug = uniq("svc_child")
    svc_deep_slug = uniq("svc_deep")
    svc_plain_slug = uniq("svc_plain")
    async with engine.begin() as c:
        root_id = await c.scalar(
            text(
                "INSERT INTO svc_catalogs (name,slug,parent_id,sort,is_active) "
                "VALUES ('Root',:slug,NULL,0,true) RETURNING id"
            ),
            {"slug": root_slug},
        )
        child_id = await c.scalar(
            text(
                "INSERT INTO svc_catalogs (name,slug,parent_id,sort,is_active) "
                "VALUES ('Child',:slug,:pid,0,true) RETURNING id"
            ),
            {"slug": child_slug, "pid": root_id},
        )
        deep_id = await c.scalar(
            text(
                "INSERT INTO svc_catalogs (name,slug,parent_id,sort,is_active) "
                "VALUES ('Deep',:slug,:pid,0,true) RETURNING id"
            ),
            {"slug": deep_slug, "pid": child_id},
        )
        svc_root_id = await c.scalar(
            text(
                "INSERT INTO services (slug,name,price,currency,delivery,catalog_id,is_active) "
                "VALUES (:slug,'Root svc','1.00','RUB','key',:cid,true) RETURNING id"
            ),
            {"slug": svc_root_slug, "cid": root_id},
        )
        svc_child_id = await c.scalar(
            text(
                "INSERT INTO services (slug,name,price,currency,delivery,catalog_id,is_active) "
                "VALUES (:slug,'Child svc','1.00','RUB','key',:cid,true) RETURNING id"
            ),
            {"slug": svc_child_slug, "cid": child_id},
        )
        svc_deep_id = await c.scalar(
            text(
                "INSERT INTO services (slug,name,price,currency,delivery,catalog_id,is_active) "
                "VALUES (:slug,'Deep svc','1.00','RUB','key',:cid,true) RETURNING id"
            ),
            {"slug": svc_deep_slug, "cid": deep_id},
        )
        svc_plain_id = await c.scalar(
            text(
                "INSERT INTO services (slug,name,price,currency,delivery,catalog_id,is_active) "
                "VALUES (:slug,'Plain svc','1.00','RUB','key',NULL,true) RETURNING id"
            ),
            {"slug": svc_plain_slug},
        )

    detail = await http.get(f"/api/v1/catalog/services/by-slug/{svc_child_slug}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["id"] == svc_child_id
    assert detail.json()["catalog_id"] == child_id
    assert detail.json()["slug"] == svc_child_slug
    missing = await http.get(f"/api/v1/catalog/services/by-slug/{uniq('missing_svc')}")
    assert missing.status_code == 404, missing.text

    exact = await http.get(
        "/api/v1/catalog/services",
        params={"catalog_id": root_id, "limit": 100},
    )
    assert exact.status_code == 200, exact.text
    exact_ids = {item["id"] for item in exact.json()["items"]}
    assert svc_root_id in exact_ids
    assert svc_child_id not in exact_ids

    nested = await http.get(
        "/api/v1/catalog/services",
        params={"catalog_id": root_id, "include_children": "true", "limit": 100},
    )
    assert nested.status_code == 200, nested.text
    nested_ids = {item["id"] for item in nested.json()["items"]}
    assert {svc_root_id, svc_child_id, svc_deep_id} <= nested_ids
    assert svc_plain_id not in nested_ids


async def test_services_json_columns_default_when_omitted(engine):
    """Регресс: params/settings должны получать серверный дефолт '{}',

    а не падать NotNullViolationError, если insert их не указывает явно
    (как это делают часть сидеров/внешних скриптов).
    """
    slug = uniq("bare_svc")
    async with engine.begin() as c:
        row = await c.execute(
            text(
                "INSERT INTO services (slug,name,price,currency,delivery,is_active) "
                "VALUES (:slug,'Bare svc','1.00','RUB','key',true) "
                "RETURNING params, settings"
            ),
            {"slug": slug},
        )
        params, settings = row.one()
    assert params == {}
    assert settings == {}


async def test_promo_catalog_conditions_defaults_when_omitted(engine):
    """Регресс: promo_catalogs.conditions тоже должен иметь серверный дефолт."""
    slug = uniq("bare_cat")
    async with engine.begin() as c:
        row = await c.execute(
            text(
                "INSERT INTO promo_catalogs (name,slug,kind,value,is_active) "
                "VALUES ('Bare cat',:slug,'bonus','1.00',true) "
                "RETURNING conditions"
            ),
            {"slug": slug},
        )
        (conditions,) = row.one()
    assert conditions == {}


async def test_order_key_delivery(http, new_user, seed, engine):
    sid = await seed.key_service(price="10.00", keys=2)
    login, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )

    r = await http.post(
        "/api/v1/user/services/create", json={"service_id": sid}, headers=hdr
    )
    assert r.status_code in (200, 201), r.text
    body = r.json()
    assert body["status"] in ("pending", "active")
    body = await _wait_order_active(http, hdr, body["id"])
    assert body["status"] == "active"
    assert "key" in body["public_data"]


async def test_create_service_idempotency_key(http, new_user, seed, engine):
    sid = await seed.lua_service(price="5.00")
    login, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )
    header = {**hdr, "Idempotency-Key": uniq("idem")}
    r1, r2 = await asyncio.gather(
        http.post(
            "/api/v1/user/services/create", json={"service_id": sid}, headers=header
        ),
        http.post(
            "/api/v1/user/services/create", json={"service_id": sid}, headers=header
        ),
    )
    assert r1.status_code == 201, r1.text
    assert r2.status_code == 201, r2.text
    assert r1.headers.get("location", "").endswith(f"/services/{r1.json()['id']}")
    assert r2.json()["id"] == r1.json()["id"]
    body = await _wait_order_active(http, hdr, r1.json()["id"])
    assert body["status"] == "active"

    async with engine.begin() as c:
        balance = await c.scalar(
            text("SELECT balance FROM accounts WHERE login=:l"), {"l": login}
        )
        count = await c.scalar(
            text(
                "SELECT count(*) FROM user_services us "
                "JOIN accounts a ON a.id=us.account_id WHERE a.login=:l"
            ),
            {"l": login},
        )
    assert float(balance) == 95.0
    assert count == 1

    r3 = await http.post(
        "/api/v1/user/services/create",
        json={"service_id": sid + 100000},
        headers=header,
    )
    assert r3.status_code == 409, r3.text


async def test_tasklog_archive_consumer_writes_async(http, new_user, seed, engine):
    async with engine.begin() as c:
        before_id = await c.scalar(text("SELECT COALESCE(max(id), 0) FROM task_archive"))
    sid = await seed.lua_service(price="1.00")
    login, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )
    r = await http.post(
        "/api/v1/user/services/create", json={"service_id": sid}, headers=hdr
    )
    assert r.status_code == 201, r.text
    await _wait_order_active(http, hdr, r.json()["id"])

    async def _archived():
        async with engine.begin() as c:
            return await c.scalar(
                text(
                    "SELECT count(*) FROM task_archive "
                    "WHERE id > :before AND kind='lua' "
                    "AND operation='run_script' AND status='success'"
                ),
                {"before": before_id},
            )

    await wait_until(_archived, lambda n: (n or 0) > 0, timeout=20, interval=0.5)


async def test_provider_service_purchase_callback_delivers_async(
    http, new_user, seed, engine
):
    provider = await seed.pay_provider(secret=CALLBACK_SECRET)
    sid = await seed.lua_service(price="5.00")
    _login, hdr = await _auth(http, new_user)
    r = await http.post(
        "/api/v1/user/purchases/create",
        json={
            "target": "service",
            "service_id": sid,
            "provider": provider,
        },
        headers=hdr,
    )
    assert r.status_code == 201, r.text
    payment = r.json()
    assert payment["status"] == "pending"
    assert payment["operation_id"] is not None
    await _wait_payment_url(http, hdr, payment["id"])
    usvc_id = payment["user_svc_id"]
    r = await http.post(
        f"/api/v1/callback/payment/{provider}",
        json={
            "payment_id": payment["id"],
            "success": True,
            "sign": CALLBACK_SECRET,
        },
    )
    assert r.status_code == 200, r.text
    body = await _wait_order_active(http, hdr, usvc_id)
    assert body["status"] == "active"
    assert body["public_data"].get("message") == "hi"
    assert body.get("operation_id") is not None
    op = await _wait_operation_terminal(http, hdr, body["operation_id"])
    assert op["status"] == "succeeded"
    assert op["kind"] == "service.create"

    async with engine.begin() as c:
        pay_status = await c.scalar(
            text("SELECT status FROM payments WHERE id=:i"),
            {"i": payment["id"]},
        )
    assert pay_status == "paid"


async def test_account_sse_stream_receives_event(http, new_user, cfg):
    _login, _pwd, tokens = await new_user()
    cookie_hdr = {"Cookie": f"sb_access={tokens['access_token']}"}
    me = await http.get("/api/v1/user/me", headers=cookie_hdr)
    me.raise_for_status()
    account_id = me.json()["id"]

    async with http.stream(
        "GET", "/api/v1/user/events/stream", headers=cookie_hdr
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        lines = response.aiter_lines()

        async def _read_until(predicate, timeout=10):
            async def _next():
                async for line in lines:
                    if predicate(line):
                        return line
                raise AssertionError("stream closed")

            return await asyncio.wait_for(_next(), timeout=timeout)

        await _read_until(lambda line: line.startswith("retry:"))
        vk = valkey.from_url(cfg.valkey_url, decode_responses=True)
        try:
            await publish_account_event(
                vk,
                account_id,
                "order.updated",
                {"order_id": 1, "service_id": 2, "status": "active"},
            )
        finally:
            await vk.aclose()
        event_line = await _read_until(lambda line: line == "event: order.updated")
        assert event_line == "event: order.updated"
        data_line = await _read_until(lambda line: line.startswith("data: "))
        assert '"status":"active"' in data_line


async def test_account_sse_rejects_missing_and_revoked_session(http, new_user):
    async with http.stream(
        "GET", "/api/v1/user/events/stream", timeout=5
    ) as response:
        assert response.status_code == 401

    _login, _pwd, tokens = await new_user()
    r = await http.post(
        "/api/v1/auth/logout",
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert r.status_code == 204, r.text

    async with http.stream(
        "GET",
        "/api/v1/user/events/stream",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
        timeout=5,
    ) as response:
        assert response.status_code == 401


async def test_account_sse_stream_receives_order_lifecycle(
    http, new_user, seed, engine
):
    login, hdr = await _auth(http, new_user)
    sid = await seed.key_service(price="10.00")
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"),
            {"l": login},
        )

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
            "/api/v1/user/services/create",
            json={"service_id": sid},
            headers={**hdr, "Idempotency-Key": uniq("sse")},
        )
        assert r.status_code == 201, r.text
        order_id = r.json()["id"]
        assert r.json()["status"] == "pending"

        seen: dict[str, dict] = {}
        for _ in range(10):
            name, data = await _next_event(timeout=20)
            if data.get("order_id") != order_id:
                continue
            seen[name] = data
            if (
                "order.created" in seen
                and seen.get("order.updated", {}).get("status") == "active"
            ):
                break
        assert seen.get("order.created", {}).get("status") == "pending"
        assert seen.get("order.updated", {}).get("status") == "active"


async def test_processing_lease_recovered_by_scheduler(
    http, new_user, seed, engine
):
    sid = await seed.lua_service(price="1.00")
    login, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        account_id = await c.scalar(
            text("SELECT id FROM accounts WHERE login=:l"), {"l": login}
        )
        usvc_id = await c.scalar(
            text(
                "INSERT INTO user_services "
                "(account_id, service_id, status, price, duration, private_data) "
                "VALUES (:aid,:sid,'pending',1.00,3600,"
                "CAST('{\"charged_via\":\"balance\"}' AS JSON)) RETURNING id"
            ),
            {"aid": account_id, "sid": sid},
        )
        await c.execute(
            text(
                "INSERT INTO scheduled_tasks "
                "(dedup_key, task_kind, ref_id, payload, run_at, status, "
                " attempts, max_attempts, locked_until, version, created_at, updated_at) "
                "VALUES (:d,'svc_deliver',:rid,CAST('{\"via\":\"balance\"}' AS JSONB),"
                " now() - interval '1 minute','processing',0,5,"
                " now() - interval '1 minute',1,now(),now())"
            ),
            {"d": f"dlv:{usvc_id}", "rid": usvc_id},
        )

    async def _state():
        async with engine.begin() as c:
            return await c.scalar(
                text("SELECT status FROM user_services WHERE id=:i"),
                {"i": usvc_id},
            )

    body = await wait_until(
        _state, lambda s: s == "active", timeout=60, interval=0.5
    )
    assert body == "active"


async def test_outbox_enqueue_does_not_rearm_processing(engine):
    sm = async_sessionmaker(engine, expire_on_commit=False)
    key = uniq("dlv_test")
    # Далёкий run_at: живой scheduler в integration-стеке не должен успеть
    # диспатчить синтетическую задачу между commit и проверкой статуса.
    future_run_at = utc_now() + timedelta(hours=2)
    async with sm() as session:
        mngr = ScheduledTasksMngr(session)
        await mngr.upsert(
            dedup_key=key,
            task_kind="svc_deliver",
            ref_id=1,
            run_at=future_run_at,
            rearm=False,
        )
        await session.commit()
    async with sm() as session:
        row = await session.scalar(
            select(ScheduledTaskModel).where(ScheduledTaskModel.dedup_key == key)
        )
        assert row is not None
        row.status = "processing"
        await session.commit()
    try:
        async with sm() as session:
            await ScheduledTasksMngr(session).upsert(
                dedup_key=key,
                task_kind="svc_deliver",
                ref_id=1,
                run_at=future_run_at,
                rearm=False,
            )
            await session.commit()
        async with sm() as session:
            row = await session.scalar(
                select(ScheduledTaskModel).where(ScheduledTaskModel.dedup_key == key)
            )
            assert row is not None and row.status == "processing"
        async with sm() as session:
            await ScheduledTasksMngr(session).reschedule(key, future_run_at)
            await session.commit()
        async with sm() as session:
            row = await session.scalar(
                select(ScheduledTaskModel).where(ScheduledTaskModel.dedup_key == key)
            )
            assert row is not None and row.status == "pending"
            assert row.locked_until is None
    finally:
        async with sm() as session:
            row = await session.scalar(
                select(ScheduledTaskModel).where(ScheduledTaskModel.dedup_key == key)
            )
            if row is not None:
                await session.delete(row)
                await session.commit()


async def test_order_lua_delivery_runs_script(http, new_user, seed, engine):
    sid = await seed.lua_service(price="5.00")
    login, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )

    r = await http.post(
        "/api/v1/user/services/create", json={"service_id": sid}, headers=hdr
    )
    assert r.status_code in (200, 201), r.text
    body = r.json()
    assert body["status"] in ("pending", "active")
    body = await _wait_order_active(http, hdr, body["id"])
    assert body["status"] == "active"
    # demo_service.lua читает service.params.message == "hi"
    assert body["public_data"].get("message") == "hi"


async def test_service_expiry_via_billing_loop(http, new_user, seed, engine):
    sid = await seed.lua_service_timed(price="5.00", duration=2)
    login, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )

    r = await http.post(
        "/api/v1/user/services/create", json={"service_id": sid}, headers=hdr
    )
    assert r.status_code in (200, 201), r.text
    body = r.json()
    assert body["status"] in ("pending", "active")
    body = await _wait_order_active(http, hdr, body["id"])
    assert body["status"] == "active"
    assert body["expires_at"] is not None
    usvc_id = body["id"]

    async def _state():
        async with engine.begin() as c:
            return await c.scalar(
                text("SELECT status FROM user_services WHERE id=:i"), {"i": usvc_id}
            )

    # billing-loop должен пометить услугу истёкшей после наступления expires_at.
    await wait_until(_state, lambda s: s == "expired", timeout=30, interval=1)

    sid = await seed.key_service(price="10.00", keys=1)
    _, hdr = await _auth(http, new_user)
    r = await http.post(
        "/api/v1/user/services/create", json={"service_id": sid}, headers=hdr
    )
    # нет баланса -> ошибка (402/400/409 в зависимости от реализации)
    assert r.status_code >= 400
    assert r.status_code != 500


async def test_payment_topup_and_callback(http, new_user, seed):
    provider = await seed.pay_provider(secret=CALLBACK_SECRET)
    _, hdr = await _auth(http, new_user)

    r = await http.post(
        "/api/v1/user/purchases/create",
        json={
            "amount": "40.00",
            "provider": provider,
            "target": "balance",
            "return_url": "/d",
        },
        headers=hdr,
    )
    assert r.status_code == 201, r.text
    payment = r.json()
    assert payment["status"] == "pending"
    assert payment["operation_id"] is not None
    assert r.headers.get("location", "").endswith(f"/purchases/{payment['id']}")
    pid = payment["id"]

    # Lua create выполняется worker'ом: pay_url появляется через polling/SSE.
    live_payment = await _wait_payment_url(http, hdr, pid)
    assert live_payment["payment_url"]
    assert live_payment.get("operation_id") is not None
    op = await _wait_operation_terminal(http, hdr, payment["operation_id"])
    assert op["status"] == "succeeded"
    assert op["result"]["payment_url"]

    r = await http.post(
        f"/api/v1/callback/payment/{provider}",
        json={"payment_id": pid, "success": True, "sign": CALLBACK_SECRET},
    )
    assert r.status_code == 200, r.text

    async def _fetch_status():
        resp = await http.get("/api/v1/user/purchases", headers=hdr)
        resp.raise_for_status()
        row = next((p for p in resp.json()["items"] if p["id"] == pid), None)
        return row and row["status"]

    status_val = await wait_until(_fetch_status, lambda s: s == "paid", timeout=30)
    assert status_val == "paid"


async def test_payment_get_callback_and_cross_method_idempotency(
    http, new_user, seed, engine
):
    provider = await seed.pay_provider(secret=CALLBACK_SECRET)
    login, hdr = await _auth(http, new_user)
    r = await http.post(
        "/api/v1/user/purchases/create",
        json={
            "amount": "40.00",
            "provider": provider,
            "target": "balance",
            "return_url": "/d",
        },
        headers=hdr,
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    await _wait_payment_url(http, hdr, pid)
    callback_url = f"/api/v1/callback/payment/{provider}"

    r = await http.get(
        callback_url,
        params={"payment_id": pid, "success": True, "sign": "deadbeef"},
    )
    assert r.status_code == 401, r.text

    payload = {"payment_id": pid, "success": True, "sign": CALLBACK_SECRET}
    for method in ("GET", "GET", "POST"):
        if method == "GET":
            r = await http.get(callback_url, params=payload)
        else:
            r = await http.post(callback_url, json=payload)
        assert r.status_code == 200, r.text
        assert r.json()["id"] == pid
        assert r.json()["status"] == "paid"

    async with engine.begin() as c:
        balance = await c.scalar(
            text("SELECT balance FROM accounts WHERE login=:login"),
            {"login": login},
        )
    assert float(balance) == 40.0


async def test_purchase_rejects_foreign_return_url(http, new_user, seed):
    """Open-redirect через доверенный payment-провайдер ()."""
    provider = await seed.pay_provider(secret=CALLBACK_SECRET)
    _, hdr = await _auth(http, new_user)
    r = await http.post(
        "/api/v1/user/purchases/create",
        json={
            "amount": "10.00",
            "provider": provider,
            "target": "balance",
            "return_url": "https://evil.example.com/phish",
        },
        headers=hdr,
    )
    assert r.status_code == 400, r.text


async def test_callback_bad_signature_rejected(http, new_user, seed):
    provider = await seed.pay_provider(secret=CALLBACK_SECRET)
    _, hdr = await _auth(http, new_user)
    r = await http.post(
        "/api/v1/user/purchases/create",
        json={"amount": "10.00", "provider": provider, "target": "balance"},
        headers=hdr,
    )
    pid = r.json()["id"]
    r = await http.post(
        f"/api/v1/callback/payment/{provider}",
        json={"payment_id": pid, "success": True, "sign": "deadbeef"},
    )
    assert r.status_code == 401


async def test_referral_bonus_credited_on_service_purchase(
    http, new_user, seed, engine
):
    # Реферер регистрируется и получает свой ref_code.
    _, _, ref_tokens = await new_user()
    ref_hdr = {"Authorization": f"Bearer {ref_tokens['access_token']}"}
    me = await http.get("/api/v1/user/me", headers=ref_hdr)
    me.raise_for_status()
    ref_code = me.json()["ref_code"]
    assert ref_code

    # Глобальный процент отчислений реферреру = 10%.
    async with engine.begin() as c:
        await c.execute(
            text(
                "INSERT INTO settings (key,value,is_secret) VALUES "
                "('referral.percent','10',false) "
                "ON CONFLICT (key) DO UPDATE SET value='10'"
            )
        )

    # Приглашённый пользователь регистрируется по коду и покупает услугу.
    sid = await seed.key_service(price="10.00", keys=1)
    login, _, _ = await new_user(ref_code)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )
        referrer_id = await c.scalar(
            text("SELECT id FROM accounts WHERE ref_code=:c"), {"c": ref_code}
        )
        invited_ref = await c.scalar(
            text("SELECT referred_by FROM accounts WHERE login=:l"), {"l": login}
        )
    assert invited_ref == referrer_id

    r = await http.post(
        "/api/v1/auth/login", json={"login": login, "password": "secret123"}
    )
    r.raise_for_status()
    inv_hdr = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = await http.post(
        "/api/v1/user/services/create", json={"service_id": sid}, headers=inv_hdr
    )
    assert r.status_code in (200, 201), r.text
    body = await _wait_order_active(http, inv_hdr, r.json()["id"])
    assert body["status"] == "active"

    # Рефереру начислено 10% от 10.00 = 1.00 на бонусный баланс.
    async with engine.begin() as c:
        bonus = await c.scalar(
            text("SELECT bonus_balance FROM accounts WHERE id=:i"),
            {"i": referrer_id},
        )
    assert str(bonus) == "1.00"


async def test_scheduler_cancels_task_on_service_delete(http, new_user, seed, engine):
    """Удаление активной срочной услуги отменяет задачу истечения в scheduled_tasks."""
    sid = await seed.lua_service_timed(price="5.00", duration=60)
    login, hdr = await _auth(http, new_user)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET balance=100 WHERE login=:l"), {"l": login}
        )

    r = await http.post(
        "/api/v1/user/services/create", json={"service_id": sid}, headers=hdr
    )
    assert r.status_code in (200, 201), r.text
    usvc_id = r.json()["id"]
    await _wait_order_active(http, hdr, usvc_id)

    async with engine.begin() as c:
        task_status = await c.scalar(
            text(
                "SELECT status FROM scheduled_tasks "
                "WHERE task_kind='svc_expire' AND ref_id=:i"
            ),
            {"i": usvc_id},
        )
    assert task_status == "pending"

    del_resp = await http.post(
        f"/api/v1/user/services/{usvc_id}/action",
        json={"action": "delete"},
        headers=hdr,
    )
    assert del_resp.status_code == 202, del_resp.text
    del_body = del_resp.json()
    assert del_body["kind"] == "service.action"
    assert del_body["status"] == "pending"
    assert del_resp.headers.get("location", "").endswith(
        f"/operations/{del_body['id']}"
    )
    op = await _wait_operation_terminal(http, hdr, del_body["id"])
    assert op["status"] == "succeeded"

    async def _expire_task_status():
        async with engine.begin() as c:
            return await c.scalar(
                text(
                    "SELECT status FROM scheduled_tasks "
                    "WHERE task_kind='svc_expire' AND ref_id=:i"
                ),
                {"i": usvc_id},
            )

    task_status_after = await wait_until(
        _expire_task_status,
        lambda status: status == "cancelled",
        timeout=15,
        interval=0.25,
    )
    assert task_status_after == "cancelled"
