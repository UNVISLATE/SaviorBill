"""Integration: global storefront slug uniqueness, root services and slug search."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from conftest import uniq

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _admin_headers(http, new_user, seed) -> dict[str, str]:
    login, pwd, _tokens = await new_user()
    await seed.make_admin(login)
    r = await http.post(
        "/api/v1/auth/login", json={"login": login, "password": pwd}
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_admin_catalog_and_service_slug_collisions_return_409(
    http, new_user, seed
):
    hdr = await _admin_headers(http, new_user, seed)
    cat_slug = uniq("shared_cat")
    root_svc_slug = uniq("root_svc")
    new_cat_slug = uniq("cat_renamed")
    new_svc_slug = uniq("svc_renamed")

    cat = await http.post(
        "/api/v1/admin/catalogs",
        json={"name": "Shared catalog", "slug": cat_slug},
        headers=hdr,
    )
    assert cat.status_code == 201, cat.text
    cat_id = cat.json()["id"]

    taken_by_catalog = await http.post(
        "/api/v1/admin/services",
        json={"slug": cat_slug, "name": "Colliding service"},
        headers=hdr,
    )
    assert taken_by_catalog.status_code == 409, taken_by_catalog.text
    assert "catalog" in taken_by_catalog.json()["detail"]

    root_svc = await http.post(
        "/api/v1/admin/services",
        json={"slug": root_svc_slug, "name": "Root service"},
        headers=hdr,
    )
    assert root_svc.status_code == 201, root_svc.text
    svc_body = root_svc.json()
    assert svc_body["catalog_id"] is None
    svc_id = svc_body["id"]

    taken_by_service = await http.post(
        "/api/v1/admin/catalogs",
        json={"name": "Colliding catalog", "slug": root_svc_slug},
        headers=hdr,
    )
    assert taken_by_service.status_code == 409, taken_by_service.text
    assert "service" in taken_by_service.json()["detail"]

    patch_service_to_catalog = await http.patch(
        f"/api/v1/admin/services/{svc_id}",
        json={"slug": cat_slug},
        headers=hdr,
    )
    assert patch_service_to_catalog.status_code == 409, patch_service_to_catalog.text
    assert "catalog" in patch_service_to_catalog.json()["detail"]

    patch_catalog_to_service = await http.patch(
        f"/api/v1/admin/catalogs/{cat_id}",
        json={"slug": root_svc_slug},
        headers=hdr,
    )
    assert patch_catalog_to_service.status_code == 409, patch_catalog_to_service.text
    assert "service" in patch_catalog_to_service.json()["detail"]

    same_slug_ok = await http.patch(
        f"/api/v1/admin/catalogs/{cat_id}",
        json={"slug": cat_slug, "name": "Renamed catalog"},
        headers=hdr,
    )
    assert same_slug_ok.status_code == 200, same_slug_ok.text

    rename_catalog = await http.patch(
        f"/api/v1/admin/catalogs/{cat_id}",
        json={"slug": new_cat_slug},
        headers=hdr,
    )
    assert rename_catalog.status_code == 200, rename_catalog.text
    assert rename_catalog.json()["slug"] == new_cat_slug

    rename_service = await http.patch(
        f"/api/v1/admin/services/{svc_id}",
        json={"slug": new_svc_slug},
        headers=hdr,
    )
    assert rename_service.status_code == 200, rename_service.text
    assert rename_service.json()["slug"] == new_svc_slug

    # Old slug is free after rename.
    reuse_old = await http.post(
        "/api/v1/admin/catalogs",
        json={"name": "Old slug reuse", "slug": root_svc_slug},
        headers=hdr,
    )
    assert reuse_old.status_code == 201, reuse_old.text

    reuse_service_old = await http.post(
        "/api/v1/admin/services",
        json={"slug": cat_slug, "name": "Catalog old slug reuse"},
        headers=hdr,
    )
    assert reuse_service_old.status_code == 201, reuse_service_old.text


async def test_slug_registry_triggers_and_root_service_lookup(http, engine):
    cat_slug = uniq("trig_cat")
    svc_slug = uniq("trig_svc")
    root_slug = uniq("trig_root")
    freed_slug = uniq("trig_freed")

    async with engine.begin() as c:
        cat_id = await c.scalar(
            text(
                "INSERT INTO svc_catalogs (name,slug,parent_id,sort,is_active) "
                "VALUES ('Trigger catalog',:slug,NULL,0,true) RETURNING id"
            ),
            {"slug": cat_slug},
        )
        svc_id = await c.scalar(
            text(
                "INSERT INTO services (slug,name,price,currency,delivery,catalog_id,is_active) "
                "VALUES (:slug,'Catalog service','1.00','RUB','key',:cid,true) RETURNING id"
            ),
            {"slug": svc_slug, "cid": cat_id},
        )
        root_id = await c.scalar(
            text(
                "INSERT INTO services (slug,name,price,currency,delivery,catalog_id,is_active) "
                "VALUES (:slug,'Root trigger service','1.00','RUB','key',NULL,true) RETURNING id"
            ),
            {"slug": root_slug},
        )

    # Direct SQL cannot create a colliding slug across tables (trigger/registry).
    with pytest.raises(IntegrityError) as exc:
        async with engine.begin() as c:
            await c.execute(
                text(
                    "INSERT INTO services (slug,name,price,currency,delivery,catalog_id,is_active) "
                    "VALUES (:slug,'Collision','1.00','RUB','key',NULL,true)"
                ),
                {"slug": cat_slug},
            )
    assert "storefront_slugs" in str(exc.value.orig)

    # ...and cannot rename an existing row onto a slug taken in the other table.
    with pytest.raises(IntegrityError) as exc:
        async with engine.begin() as c:
            await c.execute(
                text("UPDATE services SET slug=:slug WHERE id=:id"),
                {"slug": cat_slug, "id": svc_id},
            )
    assert "storefront_slugs" in str(exc.value.orig)

    # Root service public lookup + slug search.
    detail = await http.get(f"/api/v1/catalog/services/by-slug/{root_slug}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["catalog_id"] is None
    assert detail.json()["id"] == root_id

    search = await http.get(
        "/api/v1/catalog/services", params={"q": root_slug, "limit": 100}
    )
    assert search.status_code == 200, search.text
    assert root_id in {item["id"] for item in search.json()["items"]}

    partial = await http.get(
        "/api/v1/catalog/services", params={"q": root_slug[-12:], "limit": 100}
    )
    assert partial.status_code == 200, partial.text
    assert root_id in {item["id"] for item in partial.json()["items"]}

    # Renaming frees old slug.
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE services SET slug=:new WHERE id=:id"),
            {"new": freed_slug, "id": svc_id},
        )
        await c.execute(
            text(
                "INSERT INTO svc_catalogs (name,slug,parent_id,sort,is_active) "
                "VALUES ('Reuses freed slug',:slug,NULL,0,true)"
            ),
            {"slug": svc_slug},
        )

    # Deleting a catalog releases its slug.
    async with engine.begin() as c:
        await c.execute(
            text("DELETE FROM svc_catalogs WHERE id=:id"), {"id": cat_id}
        )
        await c.execute(
            text(
                "INSERT INTO services (slug,name,price,currency,delivery,catalog_id,is_active) "
                "VALUES (:slug,'Reuses deleted catalog slug','1.00','RUB','key',NULL,true)"
            ),
            {"slug": cat_slug},
        )
