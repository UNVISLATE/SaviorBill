from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from bootstrap.init import _INIT_LOCK, _release_lock

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_release_lock_uses_atomic_compare_and_delete():
    vk = AsyncMock()

    await _release_lock(vk, "owner-token")

    vk.eval.assert_awaited_once()
    script, numkeys, key, token = vk.eval.await_args.args
    assert numkeys == 1
    assert key == _INIT_LOCK
    assert token == "owner-token"
    assert 'redis.call("GET", KEYS[1]) == ARGV[1]' in script
    assert 'redis.call("DEL", KEYS[1])' in script
    vk.get.assert_not_called()
    vk.delete.assert_not_called()
