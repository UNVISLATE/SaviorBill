"""Heartbeat mediaworker: push CPU%/RSS/current_job в ``media:metrics:{consumer}``."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time

import valkey.asyncio as valkey

from .config import Config
from .worker import Worker

log = logging.getLogger("saviorbill.media.metrics")


def _cpu_total(proc) -> float:
    """Суммарное CPU-время процесса (user+system) в секундах."""
    ct = proc.cpu_times()
    if hasattr(ct, "user"):
        return float(ct.user) + float(ct.system)
    return float(ct[0]) + float(ct[1])


class MetricsPusher:
    """Heartbeat mediaworker: CPU%/RSS (процесс + ffmpeg/ffprobe дети) и текущая задача.

    CPU считается по дельте ``cpu_times()`` между тиками для стабильного
    снимка процессов ``(pid, create_time) -> Process``: новые объекты psutil
    не дают baseline для ``cpu_percent()``, поэтому дети раньше всегда давали
    0.0. Завершившиеся PID удаляются из снимка.
    """

    def __init__(
        self, cfg: Config, vk: valkey.Valkey, worker: Worker, clock=None
    ) -> None:
        self.cfg = cfg
        self.vk = vk
        self.worker = worker
        self._clock = clock or time.monotonic
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._started_at = time.time()
        self._proc = None
        self._parent_key: tuple[int, float] | None = None
        self._child_procs: dict[tuple[int, float], object] = {}
        self._cpu_state: dict[tuple[int, float], tuple[float, float]] = {}

    def _proc_key(self, proc) -> tuple[int, float]:
        return (int(proc.pid), float(proc.create_time()))

    def _prime_baseline(self, now: float | None = None) -> None:
        """Зафиксировать стартовый снимок CPU родителя (первый тик без дельты)."""
        if self._proc is None:
            return
        import psutil

        now = self._clock() if now is None else now
        try:
            key = self._proc_key(self._proc)
            self._parent_key = key
            self._cpu_state[key] = (_cpu_total(self._proc), now)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass

    def _cpu_percent(
        self, key: tuple[int, float], total: float, now: float
    ) -> float:
        prev = self._cpu_state.get(key)
        percent = 0.0
        if prev is not None:
            prev_total, prev_ts = prev
            dt = now - prev_ts
            if dt > 0:
                percent = max(0.0, (total - prev_total) / dt * 100.0)
        self._cpu_state[key] = (total, now)
        return percent

    async def start(self) -> None:
        import psutil

        self._proc = psutil.Process(os.getpid())
        self._prime_baseline()
        self._task = asyncio.create_task(self._run(), name="media-metrics-pusher")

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
                await self._push_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - heartbeat не должен валить воркер
                log.exception("media-metrics-pusher: push error")
            await asyncio.sleep(self.cfg.metrics_interval_sec)

    async def _push_once(self) -> None:
        job = self.worker.current_job()
        current_job = json.dumps(job) if job else ""
        key = f"media:metrics:{self.cfg.consumer}"
        import psutil

        now = self._clock()
        parent = self._proc
        parent_cpu = 0.0
        parent_rss = 0
        if parent is not None:
            if self._parent_key is None:
                try:
                    self._parent_key = self._proc_key(parent)
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    self._parent_key = None
            if self._parent_key is not None:
                try:
                    parent_cpu = self._cpu_percent(
                        self._parent_key, _cpu_total(parent), now
                    )
                    parent_rss = int(parent.memory_info().rss)
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    parent_cpu = 0.0
                    parent_rss = 0

        total_cpu = parent_cpu
        total_rss = parent_rss
        subprocesses: list[dict] = []
        active_keys: set[tuple[int, float]] = set()
        children = []
        if parent is not None:
            try:
                children = parent.children(recursive=True)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                children = []

        for child in children:
            try:
                child_key = self._proc_key(child)
                stable = self._child_procs.get(child_key)
                if stable is None:
                    stable = child
                    self._child_procs[child_key] = stable
                child_cpu = self._cpu_percent(child_key, _cpu_total(stable), now)
                child_rss = int(stable.memory_info().rss)
                child_cmd = " ".join(stable.cmdline())
                child_started = float(stable.create_time())
                subprocesses.append(
                    {
                        "pid": int(stable.pid),
                        "name": stable.name(),
                        "cmdline": child_cmd,
                        "cpu_percent": round(child_cpu, 1),
                        "rss_mb": round(child_rss / (1024 * 1024), 2),
                        "started_at": child_started,
                        "running_sec": max(0.0, round(time.time() - child_started, 1)),
                    }
                )
                total_cpu += child_cpu
                total_rss += child_rss
                active_keys.add(child_key)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        # Удаляем завершившиеся/исчезнувшие дочерние процессы из снимка.
        for child_key in list(self._child_procs):
            if child_key not in active_keys:
                self._child_procs.pop(child_key, None)
                self._cpu_state.pop(child_key, None)
        for state_key in list(self._cpu_state):
            if state_key != self._parent_key and state_key not in active_keys:
                self._cpu_state.pop(state_key, None)

        await self.vk.hset(
            key,
            mapping={
                "service": "media",
                "consumer": self.cfg.consumer,
                "started_at": self._started_at,
                "last_seen_at": time.time(),
                "cpu_percent": f"{total_cpu:.2f}",
                "rss_mb": f"{total_rss / (1024 * 1024):.2f}",
                "current_job": current_job,
                "subprocesses": json.dumps(subprocesses),
            },
        )
        await self.vk.expire(key, self.cfg.metrics_ttl_sec)


__all__ = ["MetricsPusher"]
