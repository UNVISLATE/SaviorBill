"""Хеширование и проверка паролей через Argon2id."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import threading
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from telemetry import metrics as _metrics

log = logging.getLogger("saviorbill.pwd")

# memory_kib, time_cost, parallelism
ARGON2_PRESETS: dict[str, tuple[int, int, int]] = {
    "weak": (12 * 1024, 3, 1),
    "owasp": (19 * 1024, 2, 1),
    "medium": (32 * 1024, 2, 2),
    "heavy": (64 * 1024, 3, 2),
    "extreme": (128 * 1024, 4, 4),
}
_CUSTOM_MEMORY_RANGE = (8 * 1024, 1024 * 1024)
_CUSTOM_TIME_RANGE = (1, 10)
_CUSTOM_PARALLELISM_RANGE = (1, 8)
_MAX_AUTO_CONCURRENCY = 8

_ph = PasswordHasher(time_cost=2, memory_cost=32 * 1024, parallelism=2)
_ARGON2_CONCURRENCY = 1
_ARGON2_SEMAPHORE: asyncio.Semaphore | None = None
_ARGON2_SEMAPHORE_LOOP: asyncio.AbstractEventLoop | None = None
_DUMMY_HASH: str | None = None
_DUMMY_LOCK = threading.Lock()


def _read_text(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="ascii", errors="ignore").strip()
    except OSError:
        return None


def _cgroup_cpu_quota() -> int | None:
    raw = _read_text("/sys/fs/cgroup/cpu.max")
    if raw:
        parts = raw.split()
        if len(parts) >= 2 and parts[0] not in ("max", ""):
            try:
                quota, period = int(parts[0]), int(parts[1])
                if quota > 0 and period > 0:
                    return max(1, quota // period)
            except ValueError:
                pass
    for base in (
        "/sys/fs/cgroup/cpu",
        "/sys/fs/cgroup/cpu,cpuacct",
    ):
        quota_raw = _read_text(f"{base}/cpu.cfs_quota_us")
        period_raw = _read_text(f"{base}/cpu.cfs_period_us")
        if quota_raw and period_raw:
            try:
                quota, period = int(quota_raw), int(period_raw)
                if quota > 0 and period > 0:
                    return max(1, quota // period)
            except ValueError:
                pass
    return None


def effective_cpus() -> int:
    """Доступные процессоры: affinity пересекается с cgroup CPU quota."""
    affinity = None
    try:
        affinity = len(os.sched_getaffinity(0))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        affinity = None
    quota = _cgroup_cpu_quota()
    candidates = [c for c in (affinity, quota) if c and c > 0]
    if not candidates:
        candidates = [os.cpu_count() or 2]
    return max(1, min(candidates))


def _memory_limit_bytes() -> int | None:
    raw = _read_text("/sys/fs/cgroup/memory.max")
    if raw and raw != "max":
        try:
            value = int(raw)
            if 0 < value < (1 << 60):
                return value
        except ValueError:
            pass
    for path in (
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
        "/sys/fs/cgroup/memory/memory.memsw.limit_in_bytes",
    ):
        raw = _read_text(path)
        if raw:
            try:
                value = int(raw)
                if 0 < value < (1 << 60):
                    return value
            except ValueError:
                pass
    raw = _read_text("/proc/meminfo")
    if raw:
        for line in raw.splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        return int(parts[1]) * 1024
                    except ValueError:
                        return None
    return None


def _auto_concurrency(memory_kib: int) -> int:
    cpus = effective_cpus()
    concurrency = max(1, min(_MAX_AUTO_CONCURRENCY, cpus))
    limit = _memory_limit_bytes()
    if limit is not None:
        usable = int(limit * 0.75)
        per_hash = memory_kib * 1024
        if per_hash > 0:
            by_memory = max(1, usable // per_hash)
            concurrency = min(concurrency, by_memory)
        if limit < per_hash:
            log.warning(
                "Argon2 memory limit (%s bytes) is smaller than one hash (%s bytes)",
                limit,
                per_hash,
            )
    return max(1, min(_MAX_AUTO_CONCURRENCY, concurrency))


def _parse_concurrency(raw: Any, memory_kib: int) -> int:
    text = str(raw if raw is not None else "auto").strip().lower()
    if text == "auto":
        return _auto_concurrency(memory_kib)
    try:
        value = int(text)
    except ValueError as exc:
        raise ValueError(
            "ARGON2_CONCURRENCY must be 'auto' or a positive integer"
        ) from exc
    if value < 1 or value > 64:
        raise ValueError("ARGON2_CONCURRENCY must be between 1 and 64")
    return value


def resolve_preset(
    preset: str | None,
    *,
    memory_kib: int | None = None,
    time_cost: int | None = None,
    parallelism: int | None = None,
) -> tuple[int, int, int]:
    name = str(preset or "medium").strip().lower()
    if name == "custom":
        if memory_kib is None or time_cost is None or parallelism is None:
            raise ValueError(
                "ARGON2_PRESET=custom requires ARGON2_MEMORY_KIB, "
                "ARGON2_TIME_COST and ARGON2_PARALLELISM"
            )
        if not (_CUSTOM_MEMORY_RANGE[0] <= int(memory_kib) <= _CUSTOM_MEMORY_RANGE[1]):
            raise ValueError(
                f"ARGON2_MEMORY_KIB must be between {_CUSTOM_MEMORY_RANGE[0]} "
                f"and {_CUSTOM_MEMORY_RANGE[1]}"
            )
        if not (_CUSTOM_TIME_RANGE[0] <= int(time_cost) <= _CUSTOM_TIME_RANGE[1]):
            raise ValueError(
                f"ARGON2_TIME_COST must be between {_CUSTOM_TIME_RANGE[0]} "
                f"and {_CUSTOM_TIME_RANGE[1]}"
            )
        if not (
            _CUSTOM_PARALLELISM_RANGE[0]
            <= int(parallelism)
            <= _CUSTOM_PARALLELISM_RANGE[1]
        ):
            raise ValueError(
                f"ARGON2_PARALLELISM must be between "
                f"{_CUSTOM_PARALLELISM_RANGE[0]} and {_CUSTOM_PARALLELISM_RANGE[1]}"
            )
        return int(memory_kib), int(time_cost), int(parallelism)
    if name not in ARGON2_PRESETS:
        choices = "|".join([*ARGON2_PRESETS.keys(), "custom"])
        raise ValueError(f"unknown ARGON2_PRESET {name!r} (expected {choices})")
    return ARGON2_PRESETS[name]


def configure_argon2(
    *,
    preset: str | None = None,
    concurrency: Any = "auto",
    memory_kib: int | None = None,
    time_cost: int | None = None,
    parallelism: int | None = None,
    generate_dummy: bool = True,
) -> None:
    """Применить параметры Argon2id (вызывается на старте приложения)."""
    global _ph, _ARGON2_CONCURRENCY, _ARGON2_SEMAPHORE, _ARGON2_SEMAPHORE_LOOP
    global _DUMMY_HASH

    mem, time_c, par = resolve_preset(
        preset,
        memory_kib=memory_kib,
        time_cost=time_cost,
        parallelism=parallelism,
    )
    ph = PasswordHasher(time_cost=time_c, memory_cost=mem, parallelism=par)
    _ph = ph
    _ARGON2_CONCURRENCY = _parse_concurrency(concurrency, mem)
    _metrics.argon2_concurrency.set(_ARGON2_CONCURRENCY)
    _ARGON2_SEMAPHORE = None
    _ARGON2_SEMAPHORE_LOOP = None
    _DUMMY_HASH = None
    if generate_dummy:
        _DUMMY_HASH = ph.hash(secrets.token_hex(32))
    log.info(
        "Argon2 configured: memory_kib=%s time_cost=%s parallelism=%s concurrency=%s",
        mem,
        time_c,
        par,
        _ARGON2_CONCURRENCY,
    )


def configure_argon2_from_config(cfg: Any) -> None:
    configure_argon2(
        preset=getattr(cfg, "ARGON2_PRESET", "medium"),
        concurrency=getattr(cfg, "ARGON2_CONCURRENCY", "auto"),
        memory_kib=getattr(cfg, "ARGON2_MEMORY_KIB", None),
        time_cost=getattr(cfg, "ARGON2_TIME_COST", None),
        parallelism=getattr(cfg, "ARGON2_PARALLELISM", None),
    )


def argon2_concurrency() -> int:
    return _ARGON2_CONCURRENCY


def _get_semaphore() -> asyncio.Semaphore:
    global _ARGON2_SEMAPHORE, _ARGON2_SEMAPHORE_LOOP
    loop = asyncio.get_running_loop()
    if _ARGON2_SEMAPHORE is None or _ARGON2_SEMAPHORE_LOOP is not loop:
        _ARGON2_SEMAPHORE = asyncio.Semaphore(_ARGON2_CONCURRENCY)
        _ARGON2_SEMAPHORE_LOOP = loop
    return _ARGON2_SEMAPHORE


def hash_pass(raw: str) -> str:
    """Синхронный argon2id-хеш (для скриптов/тестов/seed)."""
    return _ph.hash(raw)


def verify_pass(pass_hash: str, raw: str) -> bool:
    """Проверка пароля; invalid hash не превращается в исключение."""
    try:
        return _ph.verify(pass_hash, raw)
    except (VerifyMismatchError, InvalidHashError, ValueError):
        return False


def needs_rehash(pass_hash: str) -> bool:
    """Нужен ли перехеш под текущие параметры Argon2."""
    try:
        return _ph.check_needs_rehash(pass_hash)
    except (InvalidHashError, ValueError):
        return True


def dummy_hash() -> str:
    """Argon2-хеш для выравнивания времени unknown-user логина."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        with _DUMMY_LOCK:
            if _DUMMY_HASH is None:
                _DUMMY_HASH = _ph.hash(secrets.token_hex(32))
    return _DUMMY_HASH


async def hash_pass_async(raw: str) -> str:
    """Хеширование в threadpool с ограничением concurrency."""
    async with _get_semaphore():
        _metrics.argon2_active.inc()
        try:
            return await asyncio.to_thread(hash_pass, raw)
        finally:
            _metrics.argon2_active.dec()


async def verify_pass_async(pass_hash: str, raw: str) -> bool:
    """Проверка пароля в threadpool с ограничением concurrency."""
    async with _get_semaphore():
        _metrics.argon2_active.inc()
        try:
            return await asyncio.to_thread(verify_pass, pass_hash, raw)
        finally:
            _metrics.argon2_active.dec()


__all__ = [
    "ARGON2_PRESETS",
    "argon2_concurrency",
    "configure_argon2",
    "configure_argon2_from_config",
    "dummy_hash",
    "effective_cpus",
    "hash_pass",
    "hash_pass_async",
    "needs_rehash",
    "resolve_preset",
    "verify_pass",
    "verify_pass_async",
]
