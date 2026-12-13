"""Досинхронизация новых SettingDef в уже инициализированную БД."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import bootstrap.init as init_module
from bootstrap.init import _sync_settings_seed
from core.settings_def import SETTINGS_SEED_VERSION

pytestmark = pytest.mark.unit


class _SessionCtx:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *args):
        return None


@pytest.mark.asyncio
async def test_settings_seed_sync_applies_new_keys(monkeypatch):
    vk = AsyncMock()
    vk.set = AsyncMock(return_value=True)
    session = AsyncMock()
    session.commit = AsyncMock()
    session.get = AsyncMock(return_value=None)
    mngr = SimpleNamespace(set=AsyncMock())
    monkeypatch.setattr(init_module, "_mngr", lambda *args: mngr)
    seed = AsyncMock(return_value=["billing.pay_recheck.after_sec"])
    monkeypatch.setattr(init_module, "seed_settings", seed)

    await _sync_settings_seed(
        SimpleNamespace(),
        MagicMock(return_value=_SessionCtx(session)),
        vk,
    )

    seed.assert_awaited_once()
    mngr.set.assert_awaited_once_with(
        "system.settings_seed_version",
        SETTINGS_SEED_VERSION,
        is_secret=False,
    )
    session.commit.assert_awaited_once()
    vk.eval.assert_awaited_once()


@pytest.mark.asyncio
async def test_settings_seed_sync_skips_current_version(monkeypatch):
    vk = AsyncMock()
    vk.set = AsyncMock(return_value=True)
    session = AsyncMock()
    session.get = AsyncMock(
        return_value=SimpleNamespace(value=SETTINGS_SEED_VERSION)
    )
    mngr = SimpleNamespace(set=AsyncMock())
    monkeypatch.setattr(init_module, "_mngr", lambda *args: mngr)
    seed = AsyncMock()
    monkeypatch.setattr(init_module, "seed_settings", seed)

    await _sync_settings_seed(
        SimpleNamespace(),
        MagicMock(return_value=_SessionCtx(session)),
        vk,
    )

    seed.assert_not_awaited()
    mngr.set.assert_not_awaited()
