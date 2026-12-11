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
async def test_load_plugin_waits_for_migration_lock_without_name_error(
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
        config=SimpleNamespace(STORAGE_BACKEND="fs", S3_BUCKET=None),
    )

    await mngr.load_plugin("demo")

    assert mngr.plugin_errors == {}
    assert mngr.manifests["demo"].slug == "demo"
