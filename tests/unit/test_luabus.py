"""Юнит-тесты шины Python ↔ LuaWorker (персональные ответы lua:resp:{cid})."""

from __future__ import annotations

import json
from typing import Any, Callable

import pytest

from lua.bus import LuaBus, LuaError, _MAX_DETAIL_LEN, _safe_detail
from security.sec.bus_sign import sign_fields

pytestmark = pytest.mark.unit


class FakeValkey:
    """Минимальный фейк Valkey: XADD задач + RPUSH/BLPOP персональных ответов."""

    def __init__(self) -> None:
        self._counter = 0
        self.added_tasks: list[dict] = []
        self._lists: dict[str, list[str]] = {}
        self.deleted_keys: list[str] = []

    async def xadd(self, stream: str, fields: dict, **_kwargs) -> str:
        self._counter += 1
        if "kind" in fields:
            self.added_tasks.append(dict(fields))
        return f"0-{self._counter}"

    async def rpush(self, key: str, value: str) -> int:
        self._lists.setdefault(key, []).append(value)
        return len(self._lists[key])

    async def blpop(self, keys: list[str], timeout: int = 0):
        if not keys:
            return None
        key = keys[0]
        queue = self._lists.get(key)
        if queue:
            return [key, queue.pop(0)]
        return None

    async def delete(self, key: str) -> int:
        self.deleted_keys.append(key)
        removed = len(self._lists.pop(key, []))
        return removed


def _respond(
    fake: FakeValkey,
    factory: Callable[[dict], dict | None],
    *,
    signing_key: str = "",
) -> None:
    """Перехватить XADD задачи и положить ответ в resp_key."""
    original_xadd = fake.xadd

    async def xadd(stream: str, fields: dict, **kwargs) -> str:
        entry_id = await original_xadd(stream, fields, **kwargs)
        if "kind" in fields:
            response = factory(fields)
            if response is not None:
                if signing_key:
                    response = sign_fields(signing_key, response)
                key = fields.get("resp_key") or f"lua:resp:{fields['cid']}"
                await fake.rpush(key, json.dumps(response))
        return entry_id

    fake.xadd = xadd  # type: ignore[method-assign]


def _ok_response(cid: str, data: Any) -> dict:
    return {"cid": cid, "ok": "1", "data": json.dumps(data)}


def _err_response(cid: str, data: Any) -> dict:
    return {"cid": cid, "ok": "0", "data": json.dumps(data)}


@pytest.mark.asyncio
async def test_submit_returns_cid_and_writes_task_without_response_contract():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks")
    cid = await bus.submit("eval", {"code": "return 1"})
    assert isinstance(cid, str) and len(cid) == 32
    assert len(fake.added_tasks) == 1
    task = fake.added_tasks[0]
    assert task["kind"] == "eval"
    assert json.loads(task["payload"])["code"] == "return 1"
    assert "resp_key" not in task


@pytest.mark.asyncio
async def test_call_includes_resp_key_deadline_and_memory_limit():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks", default_timeout=5, memory_warn_mb=48)
    _respond(fake, lambda f: _ok_response(f["cid"], {"result": 1}))
    await bus.call("eval", {})
    task = fake.added_tasks[0]
    assert task["resp_key"] == f"lua:resp:{task['cid']}"
    assert int(task["deadline_ms"]) > 0
    assert task["memory_warn_mb"] == "48"
    assert "lua:results" not in json.dumps(task)


@pytest.mark.asyncio
async def test_call_returns_dict_on_success():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks", default_timeout=5)
    _respond(fake, lambda f: _ok_response(f["cid"], {"result": 99}))
    assert await bus.call("eval", {"code": "return 99"}) == {"result": 99}


@pytest.mark.asyncio
async def test_call_wraps_scalar_result():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks", default_timeout=5)
    _respond(fake, lambda f: _ok_response(f["cid"], 42))
    assert await bus.call("eval", {}) == {"result": 42}


@pytest.mark.asyncio
async def test_call_raises_lua_error_on_failure():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks", default_timeout=5)
    _respond(fake, lambda f: _err_response(f["cid"], "something failed"))
    with pytest.raises(LuaError, match="something failed"):
        await bus.call("eval", {})


@pytest.mark.asyncio
async def test_call_does_not_retry_deterministic_error():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks", default_timeout=5, max_retries=2)
    _respond(fake, lambda f: _err_response(f["cid"], {"error": "bad input"}))
    with pytest.raises(LuaError):
        await bus.call("eval", {})
    assert len(fake.added_tasks) == 1


@pytest.mark.asyncio
async def test_call_retries_retryable_error():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks", default_timeout=5, max_retries=2, retry_backoff=0)
    _respond(
        fake,
        lambda f: _err_response(f["cid"], {"error": "temporary", "retryable": True}),
    )
    with pytest.raises(LuaError):
        await bus.call("eval", {})
    assert len(fake.added_tasks) == 3


@pytest.mark.asyncio
async def test_call_ignores_unrelated_cid_and_reads_next_entry():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks", default_timeout=5)
    original_rpush = fake.rpush
    original_xadd = fake.xadd

    async def xadd(stream: str, fields: dict, **kwargs) -> str:
        entry_id = await original_xadd(stream, fields, **kwargs)
        key = fields.get("resp_key")
        if "kind" in fields and key:
            await original_rpush(key, json.dumps({"cid": "othercid", "ok": "1", "data": "{}"}))
            await original_rpush(
                key, json.dumps(_ok_response(fields["cid"], {"result": 7}))
            )
        return entry_id

    fake.xadd = xadd  # type: ignore[method-assign]
    assert await bus.call("eval", {}) == {"result": 7}


# ─────────────────────────────────────────────────────────────────────────────
# _safe_detail — обрезка длинных сообщений об ошибке
# ─────────────────────────────────────────────────────────────────────────────

def test_safe_detail_keeps_short_text():
    assert _safe_detail("short error") == "short error"


def test_safe_detail_truncates_long_text():
    long_text = "x" * (_MAX_DETAIL_LEN + 50)
    result = _safe_detail(long_text)
    assert len(result) <= _MAX_DETAIL_LEN + len("…[truncated]")
    assert result.endswith("…[truncated]")


@pytest.mark.asyncio
async def test_call_error_detail_is_truncated_in_task_log():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks", default_timeout=5)
    long_error = "leaked-secret-" * 50
    _respond(fake, lambda f: _err_response(f["cid"], long_error))
    with pytest.raises(LuaError) as exc_info:
        await bus.call("eval", {})
    assert len(str(exc_info.value)) < len(long_error)


# ─────────────────────────────────────────────────────────────────────────────
# Подпись сообщений шины (BUS_SIGNING_KEY)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_signed_bus_signs_outgoing_task():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks", signing_key="shared-secret")
    await bus.submit("eval", {"code": "return 1"})
    task = fake.added_tasks[0]
    assert "ts" in task and "sig" in task


@pytest.mark.asyncio
async def test_signed_bus_rejects_unsigned_response():
    fake = FakeValkey()
    bus = LuaBus(
        fake, "lua:tasks", default_timeout=1, signing_key="shared-secret"
    )
    _respond(fake, lambda f: _ok_response(f["cid"], {"x": 1}))
    with pytest.raises(LuaError, match="таймаут"):
        await bus.call("eval", {})


@pytest.mark.asyncio
async def test_signed_bus_accepts_correctly_signed_response():
    fake = FakeValkey()
    bus = LuaBus(
        fake, "lua:tasks", default_timeout=5, signing_key="shared-secret"
    )
    _respond(
        fake,
        lambda f: _ok_response(f["cid"], {"result": 5}),
        signing_key="shared-secret",
    )
    assert await bus.call("eval", {}) == {"result": 5}


# ─────────────────────────────────────────────────────────────────────────────
# call: ретраи
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_call_default_no_retry_raises_immediately():
    fake = FakeValkey()
    bus = LuaBus(fake, "lua:tasks", default_timeout=5)
    calls = 0

    async def failing_once(kind, payload, timeout, metric_label):
        nonlocal calls
        calls += 1
        raise LuaError("timeout")

    bus._call_once = failing_once  # type: ignore[method-assign]
    with pytest.raises(LuaError):
        await bus.call("eval", {})
    assert calls == 1


@pytest.mark.asyncio
async def test_call_retries_then_succeeds():
    fake = FakeValkey()
    bus = LuaBus(
        fake, "lua:tasks", default_timeout=5, max_retries=2, retry_backoff=0
    )
    calls = 0

    async def flaky(kind, payload, timeout, metric_label):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise LuaError("временная ошибка воркера", retryable=True)
        return {"result": "ok"}

    bus._call_once = flaky  # type: ignore[method-assign]
    assert await bus.call("eval", {}) == {"result": "ok"}
    assert calls == 3


@pytest.mark.asyncio
async def test_call_retries_exhausted_raises_last_error():
    fake = FakeValkey()
    bus = LuaBus(
        fake, "lua:tasks", default_timeout=5, max_retries=2, retry_backoff=0
    )
    calls = 0

    async def always_fails(kind, payload, timeout, metric_label):
        nonlocal calls
        calls += 1
        raise LuaError(f"ошибка #{calls}", retryable=True)

    bus._call_once = always_fails  # type: ignore[method-assign]
    with pytest.raises(LuaError, match="ошибка #3"):
        await bus.call("eval", {})
    assert calls == 3


@pytest.mark.asyncio
async def test_call_retry_sleeps_backoff_between_attempts(monkeypatch):
    fake = FakeValkey()
    bus = LuaBus(
        fake, "lua:tasks", default_timeout=5, max_retries=1, retry_backoff=3
    )
    calls = 0

    async def flaky(kind, payload, timeout, metric_label):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise LuaError("timeout", retryable=True)
        return {"result": "ok"}

    bus._call_once = flaky  # type: ignore[method-assign]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("lua.bus.asyncio.sleep", fake_sleep)
    assert await bus.call("eval", {}) == {"result": "ok"}
    assert sleeps == [3]


# ─────────────────────────────────────────────────────────────────────────────
# Логи, cid и диагностика
# ─────────────────────────────────────────────────────────────────────────────

class FakeTaskLog:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def record(self, **kwargs) -> None:
        self.calls.append(kwargs)


@pytest.mark.asyncio
async def test_run_script_success_propagates_cid_and_logs_to_tasklog_and_archive():
    fake = FakeValkey()
    log = FakeTaskLog()
    saved: list[dict] = []

    async def sink(diag: dict) -> None:
        saved.append(diag)

    bus = LuaBus(fake, "lua:tasks", task_log=log, diagnostics_sink=sink)
    logs = [{"ts": 1, "level": "info", "msg": "hello"}]
    diag = {"format": "A", "reason": "error", "cid": "placeholder"}
    _respond(
        fake,
        lambda f: _ok_response(
            f["cid"],
            {"public": {"x": 1}, "private": {}, "logs": logs, "diagnostics": diag},
        ),
    )
    res = await bus.call("run_script", {"script": "x.lua"})
    assert res["public"] == {"x": 1}
    assert res["_lua_cid"] == fake.added_tasks[0]["cid"]
    assert saved and saved[0]["format"] == "A"
    ok_calls = [c for c in log.calls if c["state"] == "ok"]
    assert ok_calls and ok_calls[0]["logs"] == logs
    assert ok_calls[0]["meta"]["lua_cid"] == res["_lua_cid"]


@pytest.mark.asyncio
async def test_memory_threshold_error_persists_diagnostics_and_warns():
    fake = FakeValkey()
    log = FakeTaskLog()
    saved: list[dict] = []

    async def sink(diag: dict) -> None:
        saved.append(diag)

    bus = LuaBus(fake, "lua:tasks", task_log=log, diagnostics_sink=sink)
    logs = [{"ts": 2, "level": "warn", "msg": "near limit"}]
    diag = {
        "format": "A",
        "reason": "memory_threshold",
        "peak_memory_kb": 99999,
        "logs": logs,
        "error": "превышен порог памяти Lua",
    }
    _respond(
        fake,
        lambda f: _err_response(
            f["cid"],
            {
                "error": "превышен порог памяти Lua",
                "reason": "memory_threshold",
                "logs": logs,
                "diagnostics": diag,
            },
        ),
    )
    with pytest.raises(LuaError) as exc_info:
        await bus.call("run_script", {"script": "x.lua"})
    exc = exc_info.value
    assert exc.reason == "memory_threshold"
    assert exc.logs == logs
    assert exc.diagnostics == diag
    assert exc.lua_cid == fake.added_tasks[0]["cid"]
    assert "много памяти" in str(exc)
    assert saved and saved[0]["peak_memory_kb"] == 99999
    err_calls = [c for c in log.calls if c["state"] == "error"]
    assert err_calls
    assert err_calls[0]["logs"] == logs
    assert err_calls[0]["meta"]["memory_warn"] is True
    assert "много памяти" in err_calls[0]["meta"]["warning"]
