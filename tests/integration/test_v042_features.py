"""Integration checks for v0.4.2: domain modes, catalog access, notifications."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import text

from conftest import BASE_URL, uniq, wait_until

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _auth_headers(http, new_user):
    _login, _pwd, tokens = await new_user()
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _admin_headers(http, new_user, seed):
    login, pwd, _tokens = await new_user()
    await seed.make_admin(login)
    r = await http.post("/api/v1/auth/login", json={"login": login, "password": pwd})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_email_domain_whitelist_and_blacklist_modes(http, new_user, seed, engine):
    admin = await _admin_headers(http, new_user, seed)
    token = uniq("domain").replace("_", "")
    allowed_domain = f"allow-{token}.test"
    blocked_domain = f"block-{token}.test"

    r = await http.get("/api/v1/admin/settings/email-domains/mode", headers=admin)
    assert r.status_code == 200, r.text
    old_mode = r.json()["mode"]
    try:
        r = await http.put(
            "/api/v1/admin/settings/email-domains/mode",
            json={"mode": "whitelist"},
            headers=admin,
        )
        assert r.status_code == 200, r.text
        assert r.json()["mode"] == "whitelist"

        r = await http.post(
            "/api/v1/admin/settings/email-domains",
            json={"domain": allowed_domain, "reason": "allowed test"},
            headers=admin,
        )
        assert r.status_code == 201, r.text

        # Subdomain on label boundary is allowed in whitelist mode.
        reg_ok = await http.post(
            "/api/v1/auth/register",
            json={
                "login": uniq("wluser"),
                "email": f"user@sub.{allowed_domain}",
                "password": "secret123",
            },
        )
        assert reg_ok.status_code == 201, reg_ok.text

        reg_bad = await http.post(
            "/api/v1/auth/register",
            json={
                "login": uniq("wlbad"),
                "email": f"user@other{token}.test",
                "password": "secret123",
            },
        )
        assert reg_bad.status_code == 400, reg_bad.text
        detail = reg_bad.json().get("detail")
        assert isinstance(detail, dict) and detail.get("code") == "email_domain_not_allowed"

        # Switch back to blacklist: whitelist rows stay, blacklist applies.
        r = await http.put(
            "/api/v1/admin/settings/email-domains/mode",
            json={"mode": "blacklist"},
            headers=admin,
        )
        assert r.status_code == 200, r.text
        r = await http.post(
            "/api/v1/admin/settings/email-domains",
            json={"domain": blocked_domain, "reason": "blocked test"},
            headers=admin,
        )
        assert r.status_code == 201, r.text
        reg_blocked = await http.post(
            "/api/v1/auth/register",
            json={
                "login": uniq("bluser"),
                "email": f"user@{blocked_domain}",
                "password": "secret123",
            },
        )
        assert reg_blocked.status_code == 400, reg_blocked.text
        assert reg_blocked.json()["detail"]["code"] == "email_domain_not_allowed"
    finally:
        await http.put(
            "/api/v1/admin/settings/email-domains/mode",
            json={"mode": old_mode},
            headers=admin,
        )
        async with engine.begin() as c:
            await c.execute(
                text(
                    "DELETE FROM email_domains WHERE domain IN (:a, :b)"
                ),
                {"a": allowed_domain, "b": blocked_domain},
            )


async def test_catalog_authenticated_only_and_guest_checkout_child(
    http, new_user, seed
):
    admin = await _admin_headers(http, new_user, seed)
    r = await http.get("/api/v1/admin/settings/security", headers=admin)
    r.raise_for_status()
    original = r.json()["catalog_public"]
    try:
        patched = {**original, "access_mode": "authenticated"}
        r = await http.put(
            "/api/v1/admin/settings/security",
            json={"catalog_public": patched},
            headers=admin,
        )
        assert r.status_code == 200, r.text
        assert r.json()["catalog_public"]["access_mode"] == "authenticated"

        async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as anon_client:
            anon = await anon_client.get("/api/v1/catalog/services")
            assert anon.status_code == 401, anon.text
            assert anon.json()["detail"]["code"] == "auth_required"
            anon_catalogs = await anon_client.get("/api/v1/catalog/catalogs")
            assert anon_catalogs.status_code == 401

            branding = await anon_client.get("/api/v1/branding/client")
            branding.raise_for_status()
            assert branding.json()["catalog_access_mode"] == "authenticated"

            guest = await anon_client.post(
                "/api/v1/public/purchases/create",
                json={
                    "email": f"{uniq('guest')}@test.io",
                    "provider": "dummy",
                    "service_id": 1,
                },
            )
            assert guest.status_code == 403, guest.text

        user_hdr = await _auth_headers(http, new_user)
        authed = await http.get("/api/v1/catalog/services", headers=user_hdr)
        assert authed.status_code == 200, authed.text
    finally:
        await http.put(
            "/api/v1/admin/settings/security",
            json={"catalog_public": original},
            headers=admin,
        )
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as anon_client:
        anon_again = await anon_client.get("/api/v1/catalog/services")
        assert anon_again.status_code == 200, anon_again.text


async def test_in_app_notifications_create_deliver_and_read(http, new_user, seed):
    admin = await _admin_headers(http, new_user, seed)
    target_login, _target_pwd, target_tokens = await new_user()
    target_hdr = {"Authorization": f"Bearer {target_tokens['access_token']}"}
    me = await http.get("/api/v1/user/me", headers=target_hdr)
    me.raise_for_status()
    target_id = me.json()["id"]

    r = await http.get("/api/v1/admin/notifications/settings", headers=admin)
    r.raise_for_status()
    settings = r.json()
    assert settings["retention_days"] == 3
    old_events = dict(settings["system_events"])
    created_id: int | None = None
    try:
        new_events = {**old_events, "payment.updated": False}
        r = await http.put(
            "/api/v1/admin/notifications/settings",
            json={"system_events": new_events},
            headers=admin,
        )
        assert r.status_code == 200, r.text
        assert r.json()["system_events"]["payment.updated"] is False
        brand = await http.get("/api/v1/branding/client")
        brand.raise_for_status()
        assert brand.json()["notification_events"]["payment.updated"] is False

        preview = await http.post(
            "/api/v1/admin/notifications/audience/preview",
            json={"audience": {"mode": "accounts", "account_ids": [target_id]}},
            headers=admin,
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["count"] == 1
        assert target_login in preview.json()["sample_logins"]

        title = f"Hello {uniq('notif')}"
        r = await http.post(
            "/api/v1/admin/notifications",
            json={
                "title": title,
                "body": "Persistent test notification",
                "link": "/profile",
                "category": "promo",
                "toast": True,
                "audience": {"mode": "accounts", "account_ids": [target_id]},
            },
            headers=admin,
        )
        assert r.status_code == 201, r.text
        created = r.json()
        created_id = created["id"]
        assert created["status"] in ("sending", "scheduled", "sent")

        async def _list_notifications():
            resp = await http.get("/api/v1/user/notifications", headers=target_hdr)
            resp.raise_for_status()
            return resp.json()

        page = await wait_until(
            _list_notifications,
            lambda body: any(item["title"] == title for item in body["items"]),
            timeout=30.0,
            interval=0.3,
        )
        item = next(item for item in page["items"] if item["title"] == title)
        assert item["link"] == "/profile"
        assert item["category"] == "promo"
        assert item["toast"] is True
        assert page["unread_count"] >= 1

        r = await http.post(
            f"/api/v1/user/notifications/{item['id']}/seen", headers=target_hdr
        )
        assert r.status_code == 200, r.text
        assert r.json()["seen_at"] is not None

        r = await http.post(
            f"/api/v1/user/notifications/{item['id']}/read", headers=target_hdr
        )
        assert r.status_code == 200, r.text
        assert r.json()["read_at"] is not None

        r = await http.post("/api/v1/user/notifications/read-all", headers=target_hdr)
        assert r.status_code == 200, r.text

        async def _admin_detail():
            resp = await http.get(
                f"/api/v1/admin/notifications/{created_id}", headers=admin
            )
            resp.raise_for_status()
            return resp.json()

        detail = await wait_until(
            _admin_detail,
            lambda body: body["status"] == "sent" and body["delivered_count"] >= 1,
            timeout=30.0,
            interval=0.3,
        )
        assert detail["read_count"] >= 1

        # Scheduled/recurring notification can be cancelled.
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        r = await http.post(
            "/api/v1/admin/notifications",
            json={
                "title": f"Scheduled {uniq('notif')}",
                "body": "Later",
                "audience": {"mode": "all"},
                "scheduled_at": future,
                "recurrence": "daily",
                "repeat_until": (
                    datetime.now(timezone.utc) + timedelta(days=3)
                ).isoformat(),
            },
            headers=admin,
        )
        assert r.status_code == 201, r.text
        scheduled_id = r.json()["id"]
        assert r.json()["status"] == "scheduled"
        r = await http.post(
            f"/api/v1/admin/notifications/{scheduled_id}/cancel", headers=admin
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "cancelled"
        r = await http.delete(
            f"/api/v1/admin/notifications/{scheduled_id}", headers=admin
        )
        assert r.status_code == 204, r.text
    finally:
        await http.put(
            "/api/v1/admin/notifications/settings",
            json={"system_events": old_events},
            headers=admin,
        )
        if created_id is not None:
            await http.delete(
                f"/api/v1/admin/notifications/{created_id}", headers=admin
            )
