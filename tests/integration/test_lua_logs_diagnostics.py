"""Integration: логи LuaWorker, диагностика формата A и archive-fallback логов."""

from __future__ import annotations

import json

import pytest
import valkey.asyncio as valkey
from sqlalchemy import text

from conftest import uniq, wait_until

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _admin_headers(http, new_user, seed) -> dict[str, str]:
    login, pwd, _tokens = await new_user()
    await seed.make_admin(login)
    r = await http.post("/api/v1/auth/login", json={"login": login, "password": pwd})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_lua_logs_error_diagnostics_archive_and_fallback(
    http, new_user, seed, engine, cfg
):
    hdr = await _admin_headers(http, new_user, seed)
    async with engine.begin() as c:
        script_id = await c.scalar(
            text(
                "INSERT INTO lua_scripts (slug,name,kind,filename,is_active,actions) "
                "VALUES (:slug,'Diagnostics script','service',"
                "'services/diag_service.lua',true,'[\"create\"]') RETURNING id"
            ),
            {"slug": uniq("diag_script")},
        )

    run = await http.post(
        f"/api/v1/admin/lua/{script_id}/test-run",
        json={
            "ctx": {
                "secret": "top-secret-value",
                "nested": {"token": "tok-value", "visible": "ok"},
            }
        },
        headers=hdr,
    )
    assert run.status_code == 200, run.text
    body = run.json()
    assert body["error"] and "boom-integration" in body["error"]
    assert any("integration-script-log" in json.dumps(x) for x in body["logs"])
    diag = body["diagnostics"]
    assert diag["format"] == "A"
    assert diag["reason"] == "error"
    assert diag["script_id"] == script_id
    assert diag["ctx"]["secret"] == "***"
    assert diag["ctx"]["nested"]["token"] == "***"
    assert diag["ctx"]["nested"]["visible"] == "ok"
    assert diag["peak_memory_kb"] > 0
    assert diag["stack"]["traceback"]
    cid = diag["cid"]
    assert cid

    listed = await http.get(
        "/api/v1/admin/lua/diagnostics",
        params={"script_id": script_id},
        headers=hdr,
    )
    assert listed.status_code == 200, listed.text
    items = listed.json()
    assert items and items[0]["script_id"] == script_id
    assert items[0]["cid"] == cid
    assert items[0]["reason"] == "error"

    downloaded = await http.get(
        f"/api/v1/admin/lua/diagnostics/{items[0]['id']}/download", headers=hdr
    )
    assert downloaded.status_code == 200, downloaded.text
    payload = downloaded.json()
    assert payload["format"] == "A"
    assert payload["cid"] == cid
    assert payload["logs"]

    # Logs are available immediately from lua:log:{cid}.
    logs_resp = await http.get(
        f"/api/v1/admin/lua/executions/{cid}/logs", headers=hdr
    )
    assert logs_resp.status_code == 200, logs_resp.text
    assert logs_resp.json()["source"] == "valkey"
    assert logs_resp.json()["logs"] == body["logs"]

    # TaskLog archive stores the same logs; after Valkey TTL deletion the API
    # falls back to task_archive.
    async def archived_logs():
        async with engine.begin() as c:
            raw = await c.scalar(
                text(
                    "SELECT logs FROM task_archive WHERE task_id=:cid "
                    "ORDER BY id DESC LIMIT 1"
                ),
                {"cid": cid},
            )
        return json.loads(raw) if isinstance(raw, str) else raw

    archived = await wait_until(
        archived_logs, lambda v: isinstance(v, list) and len(v) > 0, timeout=20
    )
    assert any("integration-script-log" in json.dumps(x) for x in archived)

    vk = valkey.from_url(cfg.valkey_url, decode_responses=True)
    try:
        await vk.delete(f"lua:log:{cid}")
    finally:
        await vk.aclose()

    fallback = await http.get(
        f"/api/v1/admin/lua/executions/{cid}/logs", headers=hdr
    )
    assert fallback.status_code == 200, fallback.text
    assert fallback.json()["source"] == "archive"
    assert fallback.json()["logs"] == archived
