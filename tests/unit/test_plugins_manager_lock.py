from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from plugins import manager

pytestmark = pytest.mark.unit


class _LockedValkey:
    """Имитация инстанса, который не получил лок миграции и ждёт владельца."""

    def __init__(self) -> None:
        self.exists_calls = 0

    async def set(self, *args, **kwargs):
        return None

    async def exists(self, key: str) -> bool:
        self.exists_calls += 1
        return self.exists_calls == 1

    async def delete(self, key: str) -> None:
        return None


@pytest.mark.asyncio
async def test_load_plugin_fails_closed_when_migration_lock_is_busy(
    tmp_path, monkeypatch
):
    plugin_dir = tmp_path / "demo"
    plugin_dir.mkdir()
    (plugin_dir / "manifest.json").write_text(
        json.dumps({"slug": "demo", "name": "Demo", "version": "1.0.0"}),
        encoding="utf-8",
    )

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(manager.asyncio, "sleep", no_sleep)
    mngr = manager.PluginMngr(
        app=FastAPI(),
        plugins_dir=tmp_path,
        db_sessionmaker=None,
        vk=_LockedValkey(),
        config=SimpleNamespace(
            STORAGE_BACKEND="fs",
            S3_BUCKET=None,
            PLUGIN_MIGRATION_LOCK_TTL_SEC=60,
            PLUGIN_MIGRATION_WAIT_SEC=1,
        ),
    )

    with pytest.raises(RuntimeError, match="timed out"):
        await mngr.load_plugin("demo")

    assert mngr.active_plugins == {}
    assert "demo" not in mngr.manifests


@pytest.mark.asyncio
async def test_load_plugin_fails_closed_when_valkey_is_down(tmp_path):
    plugin_dir = tmp_path / "demo"
    plugin_dir.mkdir()
    (plugin_dir / "manifest.json").write_text(
        json.dumps({"slug": "demo", "name": "Demo", "version": "1.0.0"}),
        encoding="utf-8",
    )

    class _BrokenValkey:
        async def set(self, *args, **kwargs):
            raise RuntimeError("valkey down")

    mngr = manager.PluginMngr(
        app=FastAPI(),
        plugins_dir=tmp_path,
        db_sessionmaker=None,
        vk=_BrokenValkey(),
        config=SimpleNamespace(
            STORAGE_BACKEND="fs",
            S3_BUCKET=None,
            PLUGIN_MIGRATION_LOCK_TTL_SEC=60,
            PLUGIN_MIGRATION_WAIT_SEC=1,
        ),
    )

    with pytest.raises(RuntimeError, match="lock is unavailable"):
        await mngr.load_plugin("demo")

    assert "demo" not in mngr.manifests
