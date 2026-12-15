"""Действие триггера: исполнение Lua-скрипта."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from lifecycle.triggers.base import BaseAction
from lua.bus import LuaBus


class LuaAction(BaseAction):
    """Исполняет скрипт (``config.script_id``), передавая ему контекст события."""

    key = "lua"

    def __init__(self, bus: LuaBus | None, session: AsyncSession) -> None:
        self.bus = bus
        self.s = session

    async def run(self, event: str, ctx: dict, config: dict) -> bool:
        """Запустить Lua-скрипт с контекстом события (event + config + data).

        :arg event: идентификатор доменного события.
        :arg ctx: данные события (передаются скрипту как ``ctx.data``).
        :arg config: ``{script_id}`` (+ произвольная конфигурация действия).
        :return: ``True`` если скрипт исполнен.
        """
        from models.system_scripts import SystemScriptsModel, resolve_version
        from lua.context import LuaRunner

        script_id = config.get("script_id")
        if self.bus is None or not script_id:
            return False

        script = await self.s.get(SystemScriptsModel, int(script_id))
        if script is None or not script.is_active:
            return False

        filename, resolved_version, resolved_sha256 = await resolve_version(
            self.s, script, config.get("script_version")
        )
        # Не держим DB-транзакцию во время вызова LuaWorker.
        await self.s.commit()
        await LuaRunner(self.bus).run_trigger(
            script,
            event,
            config,
            ctx,
            filename=filename,
            version=resolved_version,
            requested_version=config.get("script_version"),
            script_sha256=resolved_sha256,
        )
        return True


__all__ = ["LuaAction"]
