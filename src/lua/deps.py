"""DI для шины LuaWorker."""

from __future__ import annotations

from fastapi import Depends, Request

from dependencies.settings import SystemSettingsMngr, get_settings_mngr
from dependencies.task_log import get_task_log
from core.config import AppConfig
from lua.bus import LuaBus
from telemetry.task_log import TaskLog


def _diagnostics_sink(request: Request):
    svc = getattr(request.app.state, "lua_diagnostics", None)
    return getattr(svc, "save", None)


def get_lua_bus(request: Request) -> LuaBus:
    """Собрать `LuaBus` из ENV-конфигурации (без настроек runtime)."""
    cfg: AppConfig = request.app.state.settings
    return LuaBus(
        request.app.state.valkey,
        cfg.LUA_TASK_STREAM,
        cfg.LUA_CALL_TIMEOUT,
        task_stream_maxlen=cfg.LUA_TASK_STREAM_MAXLEN,
        task_log=request.app.state.task_log,
        signing_key=cfg.BUS_SIGNING_KEY,
        memory_warn_mb=cfg.LUA_MEMORY_WARN_MB,
        diagnostics_sink=_diagnostics_sink(request),
    )


async def get_lua_bus_configured(
    request: Request,
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
    task_log: TaskLog = Depends(get_task_log),
) -> LuaBus:
    """`LuaBus` с runtime-настройками (таймаут/ретраи/память) из Valkey."""
    cfg: AppConfig = request.app.state.settings
    timeout = await settings.get_int("lua.call_timeout_sec", cfg.LUA_CALL_TIMEOUT)
    max_retries = await settings.get_int("lua.max_retries", 2)
    backoff = await settings.get_int("lua.retry_backoff_sec", 5)
    memory_warn_mb = await settings.get_int(
        "lua.memory_warn_mb", cfg.LUA_MEMORY_WARN_MB
    )
    return LuaBus(
        request.app.state.valkey,
        cfg.LUA_TASK_STREAM,
        default_timeout=timeout or cfg.LUA_CALL_TIMEOUT,
        max_retries=max_retries or 0,
        retry_backoff=backoff or 0,
        task_stream_maxlen=cfg.LUA_TASK_STREAM_MAXLEN,
        task_log=task_log,
        signing_key=cfg.BUS_SIGNING_KEY,
        memory_warn_mb=memory_warn_mb or cfg.LUA_MEMORY_WARN_MB,
        diagnostics_sink=_diagnostics_sink(request),
    )


__all__ = ["get_lua_bus", "get_lua_bus_configured"]
