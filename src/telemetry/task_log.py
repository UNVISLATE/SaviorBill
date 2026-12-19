"""Журнал фактов о задачах в Valkey Streams."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

import valkey.asyncio as valkey

from telemetry.otel import current_trace_id

log = logging.getLogger("saviorbill.tasklog")

_PREFIX = "tasklog:"
_EVENTS_PREFIX = "tasklog:events:"
_TERMINAL_STATES = ("ok", "error", "done", "failed")
_ERROR_STATES = ("error", "failed")


class TaskLog:
    """Пишет журнал в Valkey без обращения к БД в горячем пути."""

    def __init__(
        self,
        vk: valkey.Valkey,
        max_len: int = 500,
        ttl: int = 604_800,
        archive_mode: str = "all",
        archive_stream: str = "tasklog:archive",
    ) -> None:
        self.vk = vk
        self.max_len = max_len
        self.ttl = ttl
        self.archive_mode = (archive_mode or "all").strip().lower()
        self.archive_stream = archive_stream

    def _should_archive(self, state: str) -> bool:
        if self.archive_mode == "off":
            return False
        if self.archive_mode == "errors":
            return state in _ERROR_STATES
        return state in _TERMINAL_STATES

    async def record(
        self,
        *,
        kind: str,
        op: str,
        token_or_cid: str,
        state: str,
        detail: str | None = None,
        meta: dict | None = None,
        logs: list | None = None,
    ) -> None:
        """Записать факт в список/WS и при необходимости в stream архива."""
        entry = {
            "ts": time.time(),
            "kind": kind,
            "op": op,
            "token_or_cid": token_or_cid,
            "state": state,
            "detail": detail,
            "meta": meta,
            "logs": list(logs) if isinstance(logs, list) else [],
            "trace_id": current_trace_id(),
        }
        raw = json.dumps(entry, ensure_ascii=False)
        key = f"{_PREFIX}{kind}"
        try:
            pipe = self.vk.pipeline(transaction=False)
            pipe.lpush(key, raw)
            pipe.ltrim(key, 0, self.max_len - 1)
            pipe.expire(key, self.ttl)
            pipe.publish(f"{_EVENTS_PREFIX}{kind}", raw)
            if self._should_archive(state):
                event_id = uuid.uuid4().hex
                arch_payload = {**entry, "event_id": event_id}
                pipe.xadd(
                    self.archive_stream,
                    {
                        "event_id": event_id,
                        "payload": json.dumps(arch_payload, ensure_ascii=False),
                    },
                )
            await pipe.execute()
        except Exception:
            # Наблюдаемость не должна ломать бизнес-операцию.
            log.exception(
                "TaskLog.record failed kind=%s op=%s state=%s",
                kind,
                op,
                state,
            )

    async def tail(self, kind: str, limit: int = 100) -> list[dict]:
        """Последние ``limit`` событий (свежие сверху)."""
        raw = await self.vk.lrange(f"{_PREFIX}{kind}", 0, limit - 1)
        out: list[dict] = []
        for item in raw:
            try:
                out.append(json.loads(item))
            except (TypeError, ValueError):
                continue
        return out

    async def tail_summary(self, kind: str, limit: int = 100) -> list[dict]:
        """Последние события без ``detail``/``trace_id``."""
        return [_sanitize(entry) for entry in await self.tail(kind, limit)]


def _sanitize(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k not in ("detail", "trace_id")}


__all__ = ["TaskLog"]
