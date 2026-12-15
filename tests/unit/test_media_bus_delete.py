"""MediaBus.enqueue_delete: уникальный токен для job-lock и backend в payload."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from messaging.mediabus import MediaBus

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_enqueue_delete_has_unique_tokens_and_backend():
    vk = AsyncMock()
    bus = MediaBus(vk, task_stream="media:tasks", signing_key="")

    await bus.enqueue_delete("fs", ["a.webp", "b.webp"])
    await bus.enqueue_delete("s3", ["c.webp"])

    assert vk.xadd.await_count == 2
    first = vk.xadd.await_args_list[0].args[1]
    second = vk.xadd.await_args_list[1].args[1]
    assert first["op"] == "delete"
    assert first["backend"] == "fs"
    assert second["backend"] == "s3"
    assert first["token"].startswith("delete-")
    assert second["token"].startswith("delete-")
    assert first["token"] != second["token"]
    assert '"a.webp"' in first["payload"]
