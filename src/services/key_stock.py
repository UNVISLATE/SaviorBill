"""Снимки остатков ключей в Valkey и пост-коммит инвалидация.

Кэш — только для отображения: фактическую выдачу и резерв решает PostgreSQL
под блокировкой. TTL снимка ограничен ближайшим активным ``reserved_until``,
поэтому даже потерянная инвалидация не оставляет stale-статус дольше резерва.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime
from typing import Any, Iterable

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.event import listen
from sqlalchemy.orm import Session as SyncSession

from models.service_keys import ServiceKeysModel
from utils.datetime_utils import utc_now
from utils.degrade import VALKEY_ERRORS, note_degraded

log = logging.getLogger("saviorbill.key_stock")

KEY_PREFIX_STOCK = "cache:stock"
KEY_STATS_HITS = "cache:stats:hits"
KEY_STATS_MISSES = "cache:stats:misses"
KEY_STATS_INVALIDATIONS = "cache:stats:invalidations"

_STOCK_TTL_FALLBACK = 30
_LOW_THRESHOLD_FALLBACK = 5

_SESSION_STOCK_KEY = "stock_invalidation_vk"
_SESSION_STOCK_PENDING = "stock_invalidation_pending"
_pending_tasks: set[asyncio.Task[Any]] = set()


def stock_key(service_id: int, pool_key: str | None) -> str:
    return f"{KEY_PREFIX_STOCK}:{int(service_id)}:{pool_key or ''}"


def stock_status(available: int, threshold: int) -> str:
    """Публичный статус наличия: in_stock | low_stock | out_of_stock."""
    if available <= 0:
        return "out_of_stock"
    if available < max(1, threshold):
        return "low_stock"
    return "in_stock"


def admin_stock_status(available: int, threshold: int) -> str:
    """Админский статус наличия: ok | low | out_of_stock."""
    if available <= 0:
        return "out_of_stock"
    if available < max(1, threshold):
        return "low"
    return "ok"


def _available_condition(now: datetime):
    return and_(
        ServiceKeysModel.is_used.is_(False),
        or_(
            ServiceKeysModel.reserved_order_id.is_(None),
            ServiceKeysModel.reserved_until.is_(None),
            ServiceKeysModel.reserved_until < now,
        ),
    )


def _active_reservation_condition(now: datetime):
    return and_(
        ServiceKeysModel.is_used.is_(False),
        ServiceKeysModel.reserved_order_id.is_not(None),
        ServiceKeysModel.reserved_until.is_not(None),
        ServiceKeysModel.reserved_until > now,
    )


async def query_pool_counts(
    session,  # noqa: ANN001 - AsyncSession
    service_ids: Iterable[int],
    *,
    pool_key: str | None = None,
    now: datetime | None = None,
) -> dict[tuple[int, str], dict[str, Any]]:
    """Агрегированные остатки по (service_id, pool_key) из PostgreSQL.

    Возвращает ``{ (service_id, pool): {available, used, total, nearest_reserved_until} }``.
    """
    ids = sorted({int(sid) for sid in service_ids})
    if not ids:
        return {}
    now = now or utc_now()
    avail = _available_condition(now)
    active_res = _active_reservation_condition(now)

    stmt = (
        select(
            ServiceKeysModel.service_id,
            ServiceKeysModel.pool_key,
            func.count().filter(avail).label("available"),
            func.count().filter(ServiceKeysModel.is_used.is_(True)).label("used"),
            func.count().label("total"),
            func.min(
                case((active_res, ServiceKeysModel.reserved_until), else_=None)
            ).label("nearest_reserved_until"),
        )
        .where(ServiceKeysModel.service_id.in_(ids))
        .group_by(ServiceKeysModel.service_id, ServiceKeysModel.pool_key)
    )
    if pool_key is not None:
        stmt = stmt.where(ServiceKeysModel.pool_key == pool_key)

    rows = (await session.execute(stmt)).all()
    result: dict[tuple[int, str], dict[str, Any]] = {}
    for sid, pool, available, used, total, nearest in rows:
        result[(int(sid), str(pool or ""))] = {
            "available": int(available or 0),
            "used": int(used or 0),
            "total": int(total or 0),
            "nearest_reserved_until": nearest,
        }
    return result


async def read_stock_cache(
    vk: Any, refs: Iterable[tuple[int, str]]
) -> dict[tuple[int, str], int]:
    """MGET снимков остатков; отсутствующие/битые значения не возвращаются."""
    ref_list = list(dict.fromkeys((int(sid), str(pool or "")) for sid, pool in refs))
    if not ref_list or vk is None:
        return {}
    keys = [stock_key(sid, pool) for sid, pool in ref_list]
    try:
        raw_items = await vk.mget(keys)
    except VALKEY_ERRORS as exc:
        note_degraded("cache", exc)
        return {}

    found: dict[tuple[int, str], int] = {}
    hits = 0
    misses = 0
    for ref, raw in zip(ref_list, raw_items):
        if raw is None:
            misses += 1
            continue
        try:
            found[ref] = int(raw)
            hits += 1
        except (TypeError, ValueError):
            misses += 1
    try:
        if hits:
            await vk.incrby(KEY_STATS_HITS, hits)
        if misses:
            await vk.incrby(KEY_STATS_MISSES, misses)
    except VALKEY_ERRORS as exc:
        note_degraded("cache", exc)
    return found


async def _get_int_setting(settings: Any, key: str, default: int) -> int:
    if settings is None:
        return default
    try:
        val = await settings.get_int(key, default)
    except Exception:  # noqa: BLE001 - настройка не должна ломать чтение каталога
        return default
    return int(val) if val is not None else default


def stock_ttl_seconds(
    nearest_reserved_until: datetime | None,
    base_ttl: int,
    *,
    now: datetime | None = None,
) -> int:
    """TTL снимка: min(base_ttl, секунд до ближайшего активного reserved_until)."""
    ttl = max(1, int(base_ttl))
    if nearest_reserved_until is None:
        return ttl
    now = now or utc_now()
    if nearest_reserved_until.tzinfo is None and now.tzinfo is not None:
        nearest_reserved_until = nearest_reserved_until.replace(tzinfo=now.tzinfo)
    seconds = (nearest_reserved_until - now).total_seconds()
    if seconds <= 0:
        return 1
    return max(1, min(ttl, int(math.ceil(seconds))))


async def write_stock_snapshot(
    vk: Any,
    service_id: int,
    pool_key: str,
    available: int,
    ttl_sec: int,
) -> None:
    if vk is None:
        return
    try:
        await vk.set(stock_key(service_id, pool_key), str(int(available)), ex=max(1, ttl_sec))
    except VALKEY_ERRORS as exc:
        note_degraded("cache", exc)


async def load_stock_availability(
    session,  # noqa: ANN001 - AsyncSession
    vk: Any,
    refs: Iterable[tuple[int, str]],
    settings: Any = None,
    *,
    use_cache: bool = True,
    now: datetime | None = None,
) -> dict[tuple[int, str], int]:
    """Вернуть доступные остатки по запрошенным пулам (кэш -> SQL -> кэш)."""
    ref_list = list(dict.fromkeys((int(sid), str(pool or "")) for sid, pool in refs))
    if not ref_list:
        return {}
    now = now or utc_now()
    result: dict[tuple[int, str], int] = {}

    if use_cache and vk is not None:
        result.update(await read_stock_cache(vk, ref_list))

    missing = [ref for ref in ref_list if ref not in result]
    if missing:
        counts = await query_pool_counts(
            session, [sid for sid, _ in missing], now=now
        )
        base_ttl = await _get_int_setting(
            settings, "cache.stock.ttl_sec", _STOCK_TTL_FALLBACK
        )
        to_write: list[tuple[tuple[int, str], int, int]] = []
        for ref in missing:
            sid, pool = ref
            row = counts.get(ref)
            available = int(row["available"]) if row else 0
            nearest = row.get("nearest_reserved_until") if row else None
            result[ref] = available
            if use_cache and vk is not None:
                ttl = stock_ttl_seconds(nearest, base_ttl, now=now)
                to_write.append((ref, available, ttl))
        if to_write and use_cache and vk is not None:
            try:
                pipe = vk.pipeline(transaction=False)
                for (sid, pool), available, ttl in to_write:
                    pipe.set(stock_key(sid, pool), str(available), ex=ttl)
                await pipe.execute()
            except VALKEY_ERRORS as exc:
                note_degraded("cache", exc)
    return result


async def invalidate_stock(vk: Any, service_id: int, pool_key: str | None) -> int:
    """Удалить снимок пула и учесть инвалидацию в статистике кэша."""
    if vk is None:
        return 0
    try:
        deleted = await vk.delete(stock_key(service_id, pool_key))
        await vk.incr(KEY_STATS_INVALIDATIONS)
        return int(deleted or 0)
    except VALKEY_ERRORS as exc:
        note_degraded("cache", exc)
        return 0


async def invalidate_service_stock(vk: Any, service_id: int) -> int:
    """Удалить все снимки пулов услуги (например, при смене тарифов/удалении)."""
    if vk is None:
        return 0
    try:
        keys: list[str] = []
        async for key in vk.scan_iter(match=f"{KEY_PREFIX_STOCK}:{int(service_id)}:*", count=100):
            keys.append(key if isinstance(key, str) else key.decode())
        deleted = int(await vk.delete(*keys) or 0) if keys else 0
        await vk.incr(KEY_STATS_INVALIDATIONS)
        return deleted
    except VALKEY_ERRORS as exc:
        note_degraded("cache", exc)
        return 0


def schedule_stock_invalidation(
    session,  # noqa: ANN001 - AsyncSession
    vk: Any,
    service_id: int,
    pool_key: str | None,
) -> None:
    """Запланировать инвалидацию снимка на after_commit текущей сессии."""
    if vk is None or session is None:
        return
    info = session.info
    info[_SESSION_STOCK_KEY] = vk
    pending = info.setdefault(_SESSION_STOCK_PENDING, set())
    pending.add((int(service_id), str(pool_key or "")))


def schedule_service_stock_invalidation(
    session,  # noqa: ANN001 - AsyncSession
    vk: Any,
    service_id: int,
) -> None:
    """Сбросить все пулы услуги после коммита."""
    if vk is None or session is None:
        return
    info = session.info
    info[_SESSION_STOCK_KEY] = vk
    pending = info.setdefault(_SESSION_STOCK_PENDING, set())
    pending.add(("*", int(service_id)))


async def _run_scheduled_invalidations(
    vk: Any, pending: set[tuple[Any, ...]]
) -> None:
    for item in pending:
        if item[0] == "*":
            await invalidate_service_stock(vk, int(item[1]))
        else:
            await invalidate_stock(vk, int(item[0]), str(item[1]))


def _on_after_commit(session: SyncSession) -> None:
    info = session.info
    vk = info.pop(_SESSION_STOCK_KEY, None)
    pending = info.pop(_SESSION_STOCK_PENDING, None)
    if vk is None or not pending:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        log.warning("stock invalidation skipped: no running event loop")
        return
    task = loop.create_task(_run_scheduled_invalidations(vk, set(pending)))
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)


def _on_after_rollback(session: SyncSession) -> None:
    session.info.pop(_SESSION_STOCK_KEY, None)
    session.info.pop(_SESSION_STOCK_PENDING, None)


listen(SyncSession, "after_commit", _on_after_commit)
listen(SyncSession, "after_rollback", _on_after_rollback)


__all__ = [
    "admin_stock_status",
    "invalidate_service_stock",
    "invalidate_stock",
    "load_stock_availability",
    "query_pool_counts",
    "read_stock_cache",
    "schedule_service_stock_invalidation",
    "schedule_stock_invalidation",
    "stock_key",
    "stock_status",
    "stock_ttl_seconds",
    "write_stock_snapshot",
]
