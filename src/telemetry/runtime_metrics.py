"""Фоновые эксплуатационные метрики billing: пул БД, очереди, stream'ы, Argon2."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import valkey.asyncio as valkey
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from valkey.exceptions import ResponseError

from core.config import AppConfig
from telemetry.metrics import (
    db_pool_checkout_seconds,
    db_pool_connections,
    lua_resp_keys,
    lua_resp_keys_without_ttl,
    orders_pending_oldest_age_seconds,
    orders_pending_total,
    scheduled_tasks_lease_expired_total,
    scheduled_tasks_total,
    stream_backlog,
    stream_length,
    stream_pending,
)

log = logging.getLogger("saviorbill.runtime_metrics")

_KNOWN_SCHEDULED_STATUSES = ("pending", "dispatched", "processing", "done", "dead", "cancelled")


def instrument_pool_checkout_timing(engine: AsyncEngine) -> None:
    """Замерять время получения соединения из SQLAlchemy pool (best-effort)."""
    try:
        pool = engine.sync_engine.pool
    except AttributeError:
        return
    if getattr(pool, "_sb_checkout_timed", False):
        return
    original = getattr(pool, "_do_get", None)
    if original is None:
        return

    def _timed(*args: Any, **kwargs: Any):
        started = time.perf_counter()
        try:
            return original(*args, **kwargs)
        finally:
            db_pool_checkout_seconds.observe(time.perf_counter() - started)

    try:
        pool._do_get = _timed
        pool._sb_checkout_timed = True
    except (AttributeError, TypeError):
        return


def collect_pool_metrics(engine: AsyncEngine) -> None:
    try:
        pool = engine.sync_engine.pool
    except AttributeError:
        return
    for state, getter in (
        ("checked_out", "checkedout"),
        ("checked_in", "checkedin"),
        ("overflow", "overflow"),
        ("size", "size"),
    ):
        fn = getattr(pool, getter, None)
        if fn is None:
            continue
        try:
            db_pool_connections.labels(state=state).set(float(fn()))
        except Exception:  # noqa: BLE001 - метрики не должны ломать сбор
            continue


async def collect_db_metrics(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    async with sessionmaker() as session:
        row = (
            await session.execute(
                text(
                    "SELECT COUNT(*), COALESCE(EXTRACT(EPOCH FROM (now() - MIN(created_at))), 0) "
                    "FROM user_services WHERE status IN ('pending','provisioning')"
                )
            )
        ).one()
        orders_pending_total.set(float(row[0] or 0))
        orders_pending_oldest_age_seconds.set(float(row[1] or 0))

        rows = (await session.execute(text("SELECT status, COUNT(*) FROM scheduled_tasks GROUP BY status"))).all()
        seen = {}
        for status, count in rows:
            seen[str(status)] = int(count or 0)
        for status in _KNOWN_SCHEDULED_STATUSES:
            scheduled_tasks_total.labels(status=status).set(float(seen.get(status, 0)))
        for status, count in seen.items():
            if status not in _KNOWN_SCHEDULED_STATUSES:
                scheduled_tasks_total.labels(status=status).set(float(count))
        expired = await session.scalar(
            text(
                "SELECT COUNT(*) FROM scheduled_tasks "
                "WHERE status IN ('dispatched','processing') "
                "AND locked_until IS NOT NULL AND locked_until < now()"
            )
        )
        scheduled_tasks_lease_expired_total.set(float(expired or 0))


def _stream_pairs(cfg: AppConfig) -> list[tuple[str, str]]:
    return [
        (cfg.BILLING_READY_STREAM, cfg.BILLING_READY_GROUP),
        (cfg.LUA_TASK_STREAM, cfg.LUA_GROUP),
        (getattr(cfg, "MEDIA_TASK_STREAM", "media:tasks"), getattr(cfg, "MEDIA_GROUP", "mediaworkers")),
        (cfg.MEDIA_RESULT_STREAM, cfg.MEDIA_RESULT_GROUP),
        (cfg.MEDIA_JOB_EVENTS_STREAM, cfg.MEDIA_JOB_EVENTS_GROUP),
        (cfg.TASKLOG_ARCHIVE_STREAM, cfg.TASKLOG_ARCHIVE_GROUP),
    ]


async def collect_stream_metrics(vk: valkey.Valkey, cfg: AppConfig) -> None:
    for stream, group in _stream_pairs(cfg):
        if not stream or not group:
            continue
        try:
            length = await vk.xlen(stream)
            stream_length.labels(stream=stream).set(float(length or 0))
        except ResponseError:
            pass
        try:
            groups = await vk.xinfo_groups(stream)
        except ResponseError:
            continue
        info = next(
            (g for g in (groups or []) if str(g.get("name")) == group),
            None,
        )
        if info is None:
            continue
        pending = int(info.get("pending") or 0)
        try:
            lag = int(info.get("lag") or 0)
        except (TypeError, ValueError):
            lag = -1
        stream_pending.labels(stream=stream, group=group).set(float(pending))
        stream_backlog.labels(stream=stream, group=group).set(
            float(pending + (lag if lag > 0 else 0))
        )

    count = 0
    no_ttl = 0
    checked = 0
    try:
        async for key in vk.scan_iter(match="lua:resp:*", count=200):
            count += 1
            if checked < 100:
                checked += 1
                try:
                    ttl = await vk.ttl(key)
                    if int(ttl or 0) <= 0:
                        no_ttl += 1
                except Exception:  # noqa: BLE001
                    pass
            if count >= 5000:
                break
    except Exception:  # noqa: BLE001
        pass
    lua_resp_keys.set(float(count))
    lua_resp_keys_without_ttl.set(float(no_ttl))


class RuntimeMetricsCollector:
    """Периодический сбор метрик, которые нельзя получить из HTTP-запросов."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        engine: AsyncEngine,
        vk: valkey.Valkey,
        cfg: AppConfig,
    ) -> None:
        self.sm = sessionmaker
        self.engine = engine
        self.vk = vk
        self.cfg = cfg
        self.interval = max(5, int(getattr(cfg, "OBSERVABILITY_INTERVAL_SEC", 15)))
        self.enabled = bool(getattr(cfg, "OBSERVABILITY_COLLECTOR_ENABLED", True))
        self._task: asyncio.Task | None = None
        self._stopped = False

    async def start(self) -> None:
        if not self.enabled:
            log.info("runtime-metrics collector is disabled")
            return
        instrument_pool_checkout_timing(self.engine)
        self._task = asyncio.create_task(self._run(), name="runtime-metrics")
        log.info("runtime-metrics collector launched (interval=%ss)", self.interval)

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
                await self.collect_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("runtime-metrics: collect cycle error")
            await asyncio.sleep(self.interval)

    async def collect_once(self) -> None:
        collect_pool_metrics(self.engine)
        await collect_stream_metrics(self.vk, self.cfg)
        try:
            await collect_db_metrics(self.sm)
        except Exception:  # noqa: BLE001
            log.exception("runtime-metrics: db metrics error")


__all__ = [
    "RuntimeMetricsCollector",
    "collect_db_metrics",
    "collect_pool_metrics",
    "collect_stream_metrics",
    "instrument_pool_checkout_timing",
]
