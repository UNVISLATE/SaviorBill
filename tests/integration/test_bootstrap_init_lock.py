from __future__ import annotations

import pytest
import valkey.asyncio as valkey

from bootstrap.init import _INIT_LOCK, _release_lock

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_release_lock_preserves_foreign_owner(cfg):
    vk = valkey.from_url(cfg.valkey_url, decode_responses=True)
    try:
        await vk.set(_INIT_LOCK, "new-owner")
        await _release_lock(vk, "expired-owner")
        assert await vk.get(_INIT_LOCK) == "new-owner"

        await _release_lock(vk, "new-owner")
        assert await vk.get(_INIT_LOCK) is None
    finally:
        await vk.delete(_INIT_LOCK)
        await vk.aclose()
