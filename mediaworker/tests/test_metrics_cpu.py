"""Unit-тесты CPU-метрик MediaWorker (стабильный снимок процессов)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import psutil

from utils.metrics import MetricsPusher

pytestmark = pytest.mark.asyncio


class _FakeProc:
    def __init__(
        self,
        pid: int,
        create_time: float,
        *,
        cpu: float = 0.0,
        rss: int = 10 * 1024 * 1024,
        children: list["_FakeProc"] | None = None,
        name: str = "ffmpeg",
        cmd: list[str] | None = None,
        dead: bool = False,
    ) -> None:
        self.pid = pid
        self._create_time = create_time
        self._cpu = cpu
        self._rss = rss
        self._children = children or []
        self._name = name
        self._cmd = cmd or [name, "-i", "in.mp4"]
        self.dead = dead

    def create_time(self) -> float:
        if self.dead:
            raise psutil.NoSuchProcess(self.pid)
        return self._create_time

    def cpu_times(self):
        if self.dead:
            raise psutil.NoSuchProcess(self.pid)
        return SimpleNamespace(user=self._cpu, system=0.0)

    def memory_info(self):
        if self.dead:
            raise psutil.NoSuchProcess(self.pid)
        return SimpleNamespace(rss=self._rss)

    def children(self, recursive: bool = True):
        if self.dead:
            raise psutil.NoSuchProcess(self.pid)
        return [c for c in self._children if not c.dead]

    def cmdline(self):
        if self.dead:
            raise psutil.NoSuchProcess(self.pid)
        return list(self._cmd)

    def name(self):
        if self.dead:
            raise psutil.NoSuchProcess(self.pid)
        return self._name


@pytest.mark.asyncio
async def test_metrics_cpu_uses_stable_process_deltas_and_sums_children(monkeypatch):
    parent = _FakeProc(100, 1000.0, cpu=1.0, rss=50 * 1024 * 1024, name="python")
    child_a = _FakeProc(201, 2000.0, cpu=0.5, rss=20 * 1024 * 1024, name="ffmpeg")
    child_b = _FakeProc(202, 2001.0, cpu=4.0, rss=30 * 1024 * 1024, name="ffprobe")
    parent._children = [child_a]

    vk = AsyncMock()
    worker = SimpleNamespace(current_job=lambda: None)
    cfg = SimpleNamespace(consumer="media-1", metrics_interval_sec=10, metrics_ttl_sec=30)
    time_state = {"now": 100.0}
    pusher = MetricsPusher(cfg, vk, worker, clock=lambda: time_state["now"])
    pusher._proc = parent

    # Baseline at t=100; first tick t=110 has no CPU delta yet.
    pusher._prime_baseline()
    time_state["now"] = 110.0
    await pusher._push_once()
    mapped = vk.hset.await_args.kwargs["mapping"]
    assert mapped["cpu_percent"] == "0.00"
    assert json.loads(mapped["subprocesses"])[0]["cpu_percent"] == 0.0

    # t=120: parent +1s/10s = 10%; A +1s from baseline = 10%; new B baseline 0%.
    time_state["now"] = 120.0
    parent._cpu = 2.0
    child_a._cpu = 1.5
    parent._children = [child_a, child_b]
    await pusher._push_once()
    mapped = vk.hset.await_args.kwargs["mapping"]
    assert mapped["cpu_percent"] == "20.00"
    subs = {s["pid"]: s for s in json.loads(mapped["subprocesses"])}
    assert set(subs) == {201, 202}
    assert subs[201]["cpu_percent"] == 10.0
    assert subs[202]["cpu_percent"] == 0.0
    assert subs[201]["running_sec"] > 0

    # t=130: A finished; parent +0.5s -> 5%, B +1s -> 10%, total 15%.
    time_state["now"] = 130.0
    parent._cpu = 2.5
    child_a.dead = True
    parent._children = [child_a, child_b]
    child_b._cpu = 5.0
    await pusher._push_once()
    mapped = vk.hset.await_args.kwargs["mapping"]
    assert mapped["cpu_percent"] == "15.00"
    subs = json.loads(mapped["subprocesses"])
    assert [s["pid"] for s in subs] == [202]
    assert subs[0]["cpu_percent"] == 10.0
    # Child A snapshot/state is pruned.
    assert all(k[0] != 201 for k in pusher._child_procs)
    assert all(k[0] != 201 for k in pusher._cpu_state)
    assert any(k[0] == 202 for k in pusher._child_procs)
    vk.expire.assert_awaited_with("media:metrics:media-1", 30)


@pytest.mark.asyncio
async def test_metrics_reused_pid_with_new_create_time_is_new_baseline(monkeypatch):
    parent = _FakeProc(100, 1000.0, cpu=1.0, name="python")
    vk = AsyncMock()
    time_state = {"now": 10.0}
    pusher = MetricsPusher(
        SimpleNamespace(consumer="c", metrics_interval_sec=10, metrics_ttl_sec=30),
        vk,
        SimpleNamespace(current_job=lambda: None),
        clock=lambda: time_state["now"],
    )
    pusher._proc = parent
    pusher._prime_baseline()

    old_child = _FakeProc(300, 50.0, cpu=1.0)
    parent._children = [old_child]
    time_state["now"] = 20.0
    await pusher._push_once()
    old_child._cpu = 2.0
    time_state["now"] = 30.0
    await pusher._push_once()
    # pid 300 exits and a new process with the same pid but new create_time appears.
    old_child.dead = True
    new_child = _FakeProc(300, 500.0, cpu=9.0)
    parent._children = [new_child]
    time_state["now"] = 40.0
    await pusher._push_once()
    subs = json.loads(vk.hset.await_args.kwargs["mapping"]["subprocesses"])
    assert len(subs) == 1 and subs[0]["pid"] == 300
    assert subs[0]["started_at"] == 500.0
    assert subs[0]["cpu_percent"] == 0.0
    assert any(k == (300, 500.0) for k in pusher._child_procs)
    assert all(k != (300, 50.0) for k in pusher._child_procs)
