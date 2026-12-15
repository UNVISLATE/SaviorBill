"""Безопасная очистка Valkey Streams по подтверждённым consumer-group сообщениям."""

from __future__ import annotations

import asyncio
import logging
from typing import Iterable

import valkey.asyncio as valkey
from valkey.exceptions import ResponseError

from core.config import AppConfig

log = logging.getLogger("saviorbill.stream_retention")

_LOCK_KEY = "lock:billing:stream_retention"


def _parse_id(raw: object) -> tuple[int, int] | None:
    text = str(raw or "").strip()
    if "-" not in text:
        return None
    left, _, right = text.partition("-")
    if not left.isdigit() or not right.isdigit():
        return None
    return int(left), int(right)


def _format_id(value: tuple[int, int]) -> str:
    return f"{value[0]}-{value[1]}"


async def safe_trim_boundary(
    vk: valkey.Valkey, stream: str
) -> tuple[str | None, int]:
    """Вернуть (MINID, безопасный для XTRIM) и число групп.

    Учитывает все consumer group на stream: удалять можно только записи
    строго раньше last-delivered-id каждой группы и раньше её минимального
    pending-сообщения. Недоставленные сообщения (id > last-delivered-id)
    и PEL-сообщения остаются в stream.
    """
    try:
        groups = await vk.xinfo_groups(stream)
    except ResponseError:
        return None, 0
    if not groups:
        return None, 0

    overall: tuple[int, int] | None = None
    for info in groups:
        last_raw = info.get("last-delivered-id") if isinstance(info, dict) else None
        last = _parse_id(last_raw)
        if last is None or last == (0, 0):
            # Группа ещё не читала stream — ничего безопасно не удалить.
            return None, len(groups)
        boundary = last
        pending = 0
        try:
            pending = int(info.get("pending") or 0)
        except (TypeError, ValueError):
            pending = 0
        if pending > 0:
            try:
                rows = await vk.xpending_range(stream, str(info.get("name")), "-", "+", 1)
            except ResponseError:
                return None, len(groups)
            if not rows:
                # Pending есть по счётчику, но диапазон не отдан — не рискуем.
                return None, len(groups)
            first = rows[0]
            pending_id_raw = (
                first.get("message_id") if isinstance(first, dict) else first[0]
            )
            pending_id = _parse_id(pending_id_raw)
            if pending_id is None:
                return None, len(groups)
            if pending_id < boundary:
                boundary = pending_id
        if boundary == (0, 0):
            return None, len(groups)
        if overall is None or boundary < overall:
            overall = boundary
    if overall is None:
        return None, len(groups)
    return _format_id(overall), len(groups)


async def trim_acked_stream(vk: valkey.Valkey, stream: str) -> int:
    """Удалить из stream только уже подтверждённые обеими сторонами записи."""
    boundary, groups = await safe_trim_boundary(vk, stream)
    if boundary is None or groups <= 0:
        return 0
    try:
        removed = await vk.xtrim(stream, minid=boundary, approximate=False)
    except ResponseError:
        return 0
    return int(removed or 0)


class StreamRetention:
    """Периодическая безопасная очистка stream'ов (одна на кластер через lock)."""

    def __init__(self, vk: valkey.Valkey, cfg: AppConfig) -> None:
        self.vk = vk
        self.cfg = cfg
        self.interval = max(5, int(getattr(cfg, "STREAM_RETENTION_INTERVAL_SEC", 30)))
        self.enabled = bool(getattr(cfg, "STREAM_RETENTION_ENABLED", True))
        self._task: asyncio.Task | None = None
        self._stopped = False
        self.streams: tuple[str, ...] = tuple(
            s
            for s in (
                cfg.BILLING_READY_STREAM,
                cfg.LUA_TASK_STREAM,
                getattr(cfg, "MEDIA_TASK_STREAM", "media:tasks"),
                cfg.MEDIA_RESULT_STREAM,
                cfg.MEDIA_JOB_EVENTS_STREAM,
                cfg.TASKLOG_ARCHIVE_STREAM,
            )
            if s
        )

    async def start(self) -> None:
        if not self.enabled:
            log.info("stream-retention is disabled")
            return
        self._task = asyncio.create_task(self._run(), name="stream-retention")
        log.info(
            "stream-retention launched (interval=%ss, streams=%d)",
            self.interval,
            len(self.streams),
        )

    async def stop(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while not self._stopped:
            try:
                await self.trim_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - retention не должен ронять billing
                log.exception("stream-retention: trim cycle error")
            await asyncio.sleep(self.interval)

    async def trim_once(self, streams: Iterable[str] | None = None) -> dict[str, int]:
        lock_ttl = max(self.interval + 5, 15)
        try:
            acquired = await self.vk.set(_LOCK_KEY, "1", nx=True, ex=lock_ttl)
        except ResponseError:
            return {}
        if not acquired:
            return {}
        result: dict[str, int] = {}
        for stream in streams or self.streams:
            try:
                removed = await trim_acked_stream(self.vk, stream)
            except Exception:  # noqa: BLE001
                log.exception("stream-retention: trim %s failed", stream)
                continue
            if removed:
                result[stream] = removed
        return result


__all__ = ["StreamRetention", "safe_trim_boundary", "trim_acked_stream"]
