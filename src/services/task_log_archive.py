"""Фоновый архиватор TaskLog из Valkey Stream в PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import valkey.asyncio as valkey
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import AppConfig
from models.task_archive import TaskArchiveMngr
from utils.datetime_utils import utc_now

log = logging.getLogger("saviorbill.tasklog.archive")


class TaskLogArchiver:
    """Читает ``tasklog:archive`` consumer group и батчами пишет task_archive."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        vk: valkey.Valkey,
        cfg: AppConfig,
    ) -> None:
        self.sm = sessionmaker
        self.vk = vk
        self.cfg = cfg
        self._task: asyncio.Task | None = None
        self._stopped = False

    async def _ensure_group(self) -> None:
        try:
            await self.vk.xgroup_create(
                self.cfg.TASKLOG_ARCHIVE_STREAM,
                self.cfg.TASKLOG_ARCHIVE_GROUP,
                id="0",
                mkstream=True,
            )
        except valkey.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def start(self) -> None:
        if (self.cfg.TASKLOG_ARCHIVE_MODE or "all").strip().lower() == "off":
            log.info("tasklog-archiver is disabled (TASKLOG_ARCHIVE_MODE=off)")
            return
        await self._ensure_group()
        self._task = asyncio.create_task(self._run(), name="tasklog-archiver")
        log.info("tasklog-archiver launched (stream=%s)", self.cfg.TASKLOG_ARCHIVE_STREAM)

    async def stop(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    @staticmethod
    def _to_row(payload: dict[str, Any]) -> dict[str, Any] | None:
        event_id = str(payload.get("event_id") or "").strip()
        token = str(payload.get("token_or_cid") or "")
        kind = str(payload.get("kind") or "")
        op = str(payload.get("op") or "")
        state = str(payload.get("state") or "")
        if not event_id or not token or not kind or not op or not state:
            return None
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        duration_raw = meta.get("duration_ms") if meta else None
        try:
            duration_ms = int(duration_raw) if duration_raw is not None else None
        except (TypeError, ValueError):
            duration_ms = None
        now = utc_now()
        logs = payload.get("logs")
        if not isinstance(logs, list):
            logs = []
        return {
            "event_id": event_id,
            "task_id": token[:128],
            "kind": kind[:32],
            "operation": op[:64],
            "status": "success" if state in ("ok", "done") else "failed",
            "started_at": now,
            "finished_at": now,
            "duration_ms": duration_ms,
            "error_message": payload.get("detail") if state in ("error", "failed") else None,
            "logs": logs,
            "meta": meta,
        }

    async def _consume_batch(self, raw_entries: list[tuple[Any, dict[str, Any]]]) -> None:
        if not raw_entries:
            return
        msg_ids: list[Any] = []
        rows: list[dict[str, Any]] = []
        for msg_id, fields in raw_entries:
            payload_raw = fields.get("payload")
            try:
                payload = json.loads(payload_raw) if isinstance(payload_raw, str) else dict(payload_raw or {})
            except (TypeError, ValueError):
                log.warning("tasklog-archiver: invalid payload msg=%s", msg_id)
                msg_ids.append(msg_id)
                continue
            row = self._to_row(payload)
            if row is None:
                log.warning("tasklog-archiver: incomplete entry msg=%s", msg_id)
                msg_ids.append(msg_id)
                continue
            rows.append(row)
            msg_ids.append(msg_id)

        if rows:
            async with self.sm() as session:
                mngr = TaskArchiveMngr(session)
                await mngr.record_many(rows)
                await session.commit()
        if msg_ids:
            await self.vk.xack(
                self.cfg.TASKLOG_ARCHIVE_STREAM,
                self.cfg.TASKLOG_ARCHIVE_GROUP,
                *msg_ids,
            )

    async def _process_raw(self, stream: str, entries: Any) -> bool:
        raw: list[tuple[Any, dict[str, Any]]] = []
        for item in entries or []:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            msg_id, fields = item[0], item[1]
            if isinstance(fields, (list, tuple)):
                fields = {
                    fields[i]: fields[i + 1]
                    for i in range(0, len(fields) - 1, 2)
                }
            raw.append((msg_id, dict(fields or {})))
        if not raw:
            return True
        try:
            await self._consume_batch(raw)
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("tasklog-archiver: batch failed (%d messages)", len(raw))
            return False

    async def _reclaim_pending(self, consumer: str) -> None:
        try:
            res = await self.vk.xautoclaim(
                self.cfg.TASKLOG_ARCHIVE_STREAM,
                self.cfg.TASKLOG_ARCHIVE_GROUP,
                consumer,
                min_idle_time=30_000,
                start_id="0-0",
                count=self.cfg.TASKLOG_ARCHIVE_BATCH,
            )
            entries = res[1] if isinstance(res, (list, tuple)) and len(res) >= 2 else []
            if entries:
                await self._process_raw(self.cfg.TASKLOG_ARCHIVE_STREAM, entries)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("tasklog-archiver: reclaim error")

    async def _run(self) -> None:
        consumer = self.cfg.instance_id
        while not self._stopped:
            await self._reclaim_pending(consumer)
            try:
                resp = await self.vk.xreadgroup(
                    self.cfg.TASKLOG_ARCHIVE_GROUP,
                    consumer,
                    {self.cfg.TASKLOG_ARCHIVE_STREAM: ">"},
                    count=self.cfg.TASKLOG_ARCHIVE_BATCH,
                    block=self.cfg.TASKLOG_ARCHIVE_BLOCK_MS,
                )
            except asyncio.CancelledError:
                raise
            except (valkey.TimeoutError, asyncio.TimeoutError):
                continue
            except Exception as exc:
                log.exception("tasklog-archiver: read error")
                if "NOGROUP" in str(exc):
                    await self._ensure_group()
                await asyncio.sleep(2)
                continue
            for stream, entries in resp or []:
                ok = await self._process_raw(stream, entries)
                if not ok:
                    await asyncio.sleep(2)
                    break


__all__ = ["TaskLogArchiver"]
