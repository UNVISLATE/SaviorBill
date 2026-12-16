"""Интеграционные тесты аутентификации и RBAC (против живого стека)."""

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_health(http):
    r = await http.get("/api/health")
    assert r.status_code == 200, r.text


async def test_register_login_me_refresh_logout(http, new_user):
    login, pwd, tokens = await new_user()
    assert "access_token" in tokens and "refresh_token" in tokens

    # login
    r = await http.post("/api/v1/auth/login", json={"login": login, "password": pwd})
    assert r.status_code == 200
    access = r.json()["access_token"]
    refresh = r.json()["refresh_token"]

    # me
    r = await http.get("/api/v1/user/me", headers={"Authorization": f"Bearer {access}"})
    assert r.status_code == 200
    assert r.json()["login"] == login

    # refresh
    r = await http.post("/api/v1/auth/refresh", json={"refresh_token": refresh})
    assert r.status_code == 200
    assert "access_token" in r.json()

    # logout (отзыв refresh-токена — нужен сам refresh в теле)
    r = await http.post(
        "/api/v1/auth/logout",
        json={"refresh_token": refresh},
        headers={"Authorization": f"Bearer {access}"},
    )
    assert r.status_code in (200, 204)


async def test_user_can_inventory_and_revoke_opaque_current_session(http, new_user):
    _, _, tokens = await new_user()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    r = await http.get("/api/v1/user/me/sessions", headers=headers)
    assert r.status_code == 200, r.text
    sessions = r.json()
    assert len(sessions) == 1
    session = sessions[0]
    assert session["session_id"]
    assert "jti" not in session
    assert session["is_current"] is True
    assert session["ip"]
    assert session["user_agent"]

    r = await http.delete(
        f"/api/v1/user/me/sessions/{session['session_id']}", headers=headers
    )
    assert r.status_code == 204
    # Revoked session must be rejected immediately on REST (not only refresh).
    revoked = await http.get("/api/v1/user/me/sessions", headers=headers)
    assert revoked.status_code == 401, revoked.text


async def test_duplicate_register_conflict(http, new_user):
    login, pwd, _ = await new_user()
    r = await http.post(
        "/api/v1/auth/register",
        json={"login": login, "email": "x@test.io", "password": pwd},
    )
    assert r.status_code == 409


async def test_me_requires_auth(http):
    r = await http.get("/api/v1/user/me")
    assert r.status_code in (401, 403)


async def test_wrong_password_rejected(http, new_user):
    login, _, _ = await new_user()
    r = await http.post("/api/v1/auth/login", json={"login": login, "password": "nope"})
    assert r.status_code == 401


async def test_login_unknown_user_returns_401_not_500(http):
    for identifier in ("ghost_user", "ghost@example.test", "not an email"):
        r = await http.post(
            "/api/v1/auth/login",
            json={"login": identifier, "password": "some-password"},
        )
        assert r.status_code == 401, (identifier, r.status_code, r.text)


async def test_admin_route_forbidden_for_user(http, new_user):
    _, _, tokens = await new_user()
    r = await http.get(
        "/api/v1/admin/users",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert r.status_code == 403


async def test_admin_route_allowed_after_role_grant(http, new_user, seed):
    login, pwd, _ = await new_user()
    await seed.make_admin(login)
    # перелогиниваемся, чтобы получить токен уже с админ-ролью
    r = await http.post("/api/v1/auth/login", json={"login": login, "password": pwd})
    access = r.json()["access_token"]

    r = await http.get(
        "/api/v1/admin/users", headers={"Authorization": f"Bearer {access}"}
    )
    assert r.status_code == 200
    assert isinstance(r.json()["items"], list)

    # каталог прав доступен админу
    r = await http.get(
        "/api/v1/admin/perms", headers={"Authorization": f"Bearer {access}"}
    )
    assert r.status_code == 200
    assert "flat" in r.json() and "tree" in r.json()
