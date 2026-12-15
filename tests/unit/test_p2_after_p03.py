"""Юнит-тесты P2-1: безопасный retention Streams и event_id в TaskArchive."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from models.task_archive import TaskArchiveMngr
from services.stream_retention import (
    StreamRetention,
    safe_trim_boundary,
    trim_acked_stream,
)
from telemetry.metrics import lua_resp_keys, stream_backlog, stream_pending
from telemetry.runtime_metrics import collect_stream_metrics

pytestmark = pytest.mark.unit


class _FakeVk:
    def __init__(self, groups, pending=None, removed=5):
        self.groups = groups
        self.pending = pending or {}
        self.removed = removed
        self.xtrim_calls = []

    async def xinfo_groups(self, stream):
        return self.groups

    async def xpending_range(self, stream, group, min, max, count):
        return self.pending.get(group, [])

    async def xtrim(self, stream, *, minid, approximate=False):
        self.xtrim_calls.append((stream, minid, approximate))
        return self.removed


@pytest.mark.asyncio
async def test_safe_trim_uses_min_pending_and_last_delivered() -> None:
    vk = _FakeVk(
        groups=[
            {
                "name": "g",
                "pending": 2,
                "last-delivered-id": "1000-0",
            }
        ],
        pending={"g": [{"message_id": "900-0"}]},
    )
    boundary, groups = await safe_trim_boundary(vk, "stream")
    assert groups == 1
    assert boundary == "900-0"

    removed = await trim_acked_stream(vk, "stream")
    assert removed == 5
    assert vk.xtrim_calls == [("stream", "900-0", False)]


@pytest.mark.asyncio
async def test_safe_trim_keeps_unread_and_skips_empty_group() -> None:
    # unread entries (> last-delivered-id) не должны попасть под MINID
    vk = _FakeVk(
        groups=[{"name": "g", "pending": 0, "last-delivered-id": "100-0"}],
    )
    boundary, _ = await safe_trim_boundary(vk, "stream")
    assert boundary == "100-0"

    # группа ещё ничего не читала — не чистим
    vk.groups = [{"name": "g", "pending": 0, "last-delivered-id": "0-0"}]
    boundary, _ = await safe_trim_boundary(vk, "stream")
    assert boundary is None

    # несколько групп: берём самую отстающую границу
    vk.groups = [
        {"name": "a", "pending": 0, "last-delivered-id": "500-0"},
        {"name": "b", "pending": 0, "last-delivered-id": "300-0"},
    ]
    boundary, _ = await safe_trim_boundary(vk, "stream")
    assert boundary == "300-0"


@pytest.mark.asyncio
async def test_stream_retention_lock_single_runner() -> None:
    vk = MagicMock()
    vk.set = AsyncMock(return_value=False)
    vk.xinfo_groups = AsyncMock(return_value=[])
    cfg = SimpleNamespace(
        STREAM_RETENTION_INTERVAL_SEC=30,
        STREAM_RETENTION_ENABLED=True,
        BILLING_READY_STREAM="billing:tasks:ready",
        LUA_TASK_STREAM="lua:tasks",
        MEDIA_TASK_STREAM="media:tasks",
        MEDIA_GROUP="mediaworkers",
        MEDIA_RESULT_STREAM="media:results",
        MEDIA_JOB_EVENTS_STREAM="media:job_events",
        TASKLOG_ARCHIVE_STREAM="tasklog:archive",
    )
    retention = StreamRetention(vk, cfg)
    assert await retention.trim_once() == {}
    vk.set.assert_awaited_once()
    vk.xinfo_groups.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_collector_exposes_stream_backlog_and_resp_keys() -> None:
    class _StreamVk:
        async def xlen(self, stream):
            return 7

        async def xinfo_groups(self, stream):
            if stream == "billing:tasks:ready":
                return [
                    {
                        "name": "billingexecutors",
                        "pending": 2,
                        "lag": 5,
                        "last-delivered-id": "5-0",
                    }
                ]
            return []

        async def scan_iter(self, match="*", count=200):
            for key in ("lua:resp:1", "lua:resp:2"):
                yield key

        async def ttl(self, key):
            return 300

    cfg = SimpleNamespace(
        BILLING_READY_STREAM="billing:tasks:ready",
        BILLING_READY_GROUP="billingexecutors",
        LUA_TASK_STREAM="lua:tasks",
        LUA_GROUP="luaworkers",
        MEDIA_TASK_STREAM="media:tasks",
        MEDIA_GROUP="mediaworkers",
        MEDIA_RESULT_STREAM="media:results",
        MEDIA_RESULT_GROUP="billingmedia",
        MEDIA_JOB_EVENTS_STREAM="media:job_events",
        MEDIA_JOB_EVENTS_GROUP="billingjobevents",
        TASKLOG_ARCHIVE_STREAM="tasklog:archive",
        TASKLOG_ARCHIVE_GROUP="tasklog:archivers",
    )
    await collect_stream_metrics(_StreamVk(), cfg)

    assert stream_pending.labels(
        stream="billing:tasks:ready", group="billingexecutors"
    )._value.get() == 2
    assert stream_backlog.labels(
        stream="billing:tasks:ready", group="billingexecutors"
    )._value.get() == 7
    assert lua_resp_keys._value.get() == 2


@pytest.mark.asyncio
async def test_task_archive_record_generates_event_id_for_new_rows() -> None:
    session = AsyncMock()
    session.add = MagicMock()
    mngr = TaskArchiveMngr(session)
    entry = await mngr.record(
        task_id="cid-1",
        kind="lua",
        operation="run_script",
        status="success",
    )
    assert entry.event_id and len(entry.event_id) == 32
