"""Доставка услуг через Lua-скрипты (action-driven)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from enums import ScriptKind, ServiceAction, UsvcStatus
from lifecycle.delivery.base import BaseIssuer
from lua.context import LuaRunner, build_service_ctx
from utils.datetime_utils import utc_now

_POLL_MIN_INTERVAL = 5
_POLL_MAX_INTERVAL = 300
_POLL_DEFAULT_INTERVAL = 15
_POLL_MAX_ATTEMPTS = 60
_POLL_DEFAULT_ATTEMPTS = 20
_POLL_MAX_TTL_SEC = 7200


@dataclass(slots=True)
class PreparedLuaAction:
    payload: dict
    resolved_version: int
    action: str
    metric_label: str | None = None


def _clamp_poll_config(raw_poll: dict | None, prev: dict | None = None) -> dict:
    """Ограничить параметры poll из Lua-скрипта."""
    raw = raw_poll if isinstance(raw_poll, dict) else {}
    prev_cfg = prev if isinstance(prev, dict) else {}

    action = str(raw.get("action") or prev_cfg.get("action") or ServiceAction.POLL).strip() or ServiceAction.POLL
    try:
        interval = int(raw.get("interval_sec", prev_cfg.get("interval_sec", _POLL_DEFAULT_INTERVAL)))
    except (TypeError, ValueError):
        interval = _POLL_DEFAULT_INTERVAL
    interval = max(_POLL_MIN_INTERVAL, min(interval, _POLL_MAX_INTERVAL))

    try:
        max_attempts = int(raw.get("max_attempts", prev_cfg.get("max_attempts", _POLL_DEFAULT_ATTEMPTS)))
    except (TypeError, ValueError):
        max_attempts = _POLL_DEFAULT_ATTEMPTS
    max_attempts = max(1, min(max_attempts, _POLL_MAX_ATTEMPTS))

    backoff = str(raw.get("backoff") or prev_cfg.get("backoff") or "fixed").strip().lower()
    if backoff not in ("fixed", "exponential"):
        backoff = "fixed"

    attempts = int(prev_cfg.get("attempts", 0))
    deadline_at = prev_cfg.get("deadline_at")
    if not deadline_at:
        ttl = min(max_attempts * interval * 2, _POLL_MAX_TTL_SEC)
        ttl = max(ttl, interval * 2)
        deadline_at = (utc_now() + timedelta(seconds=ttl)).isoformat()

    return {
        "action": action,
        "interval_sec": interval,
        "max_attempts": max_attempts,
        "backoff": backoff,
        "attempts": attempts,
        "deadline_at": deadline_at,
    }


class LuaService(BaseIssuer):
    """Выполняет действие сервиса через Lua-скрипт."""

    async def prepare_action(
        self, usvc, service, acc, action: str
    ) -> PreparedLuaAction:  # noqa: ANN001 - ORM-объекты
        """Подготовить payload Lua без вызова воркера (для split-транзакции)."""
        from models.system_scripts import SystemScriptsModel, resolve_version

        if self.bus is None:
            raise RuntimeError("Lua-выдача недоступна без LuaWorker")
        if not service.lua_script_id:
            raise RuntimeError("у сервиса не задан Lua-скрипт")

        script = await self.s.get(SystemScriptsModel, service.lua_script_id)
        if script is None or not script.is_active or script.kind != ScriptKind.SERVICE:
            raise RuntimeError("Lua-скрипт сервиса неактивен")
        filename, resolved_version, resolved_sha256 = await resolve_version(
            self.s, script, service.lua_script_version
        )

        from sqlalchemy import select

        from models.user_payments import UserPaymentsModel

        payment = None
        current_payment_id = getattr(usvc, "_current_payment_id", None)
        if current_payment_id:
            payment = await self.s.get(UserPaymentsModel, current_payment_id)
        else:
            payment = await self.s.scalar(
                select(UserPaymentsModel)
                .where(UserPaymentsModel.user_svc_id == usvc.id)
                .order_by(UserPaymentsModel.id.desc())
                .limit(1)
            )

        ctx = build_service_ctx(action, acc, usvc, service, payment, script)
        payload = {"script": filename, "kind": ScriptKind.SERVICE, "ctx": ctx}
        if resolved_version is not None:
            payload["script_version"] = resolved_version
        if service.lua_script_version is not None:
            payload["requested_version"] = service.lua_script_version
        if getattr(script, "id", None) is not None:
            payload["script_id"] = script.id
        if resolved_sha256:
            payload["script_sha256"] = resolved_sha256
        slug = getattr(script, "slug", None)
        return PreparedLuaAction(
            payload=payload,
            resolved_version=resolved_version,
            action=action,
            metric_label=f"run_script:{slug}" if slug else None,
        )

    @staticmethod
    def apply_action(
        usvc,
        action: str,
        res: dict,
        resolved_version: int,
    ) -> None:  # noqa: ANN001 - ORM-объект
        """Применить результат Lua к ORM-объекту услуги."""
        if res.get("ok") is False:
            raise RuntimeError(
                str(res.get("error") or f"lua action '{action}' returned ok=false")
            )
        priv_merged = {**(usvc.private_data or {}), **(res.get("private") or {})}
        usvc.public_data = {**(usvc.public_data or {}), **(res.get("public") or {})}
        usvc.lua_script_version = resolved_version

        state = res.get("state") or res.get("status")
        if state == UsvcStatus.PROVISIONING:
            usvc.status = UsvcStatus.PROVISIONING
            priv_merged["_provisioning"] = _clamp_poll_config(
                res.get("poll"), priv_merged.get("_provisioning")
            )
        else:
            priv_merged.pop("_provisioning", None)
            if state:
                usvc.status = state
            elif action in (ServiceAction.STOP, ServiceAction.DELETE):
                usvc.status = UsvcStatus.STOPPED
            elif action == ServiceAction.FREEZE:
                usvc.status = UsvcStatus.FROZEN
            elif action in (ServiceAction.START, ServiceAction.UNFREEZE, ServiceAction.POLL):
                usvc.status = UsvcStatus.ACTIVE

        usvc.private_data = priv_merged

        expires_at = res.get("expires_at")
        if expires_at is not None:
            usvc.expires_at = datetime.fromtimestamp(int(expires_at), tz=timezone.utc)

    async def issue(self, usvc, service, acc) -> None:  # noqa: ANN001 - ORM-объекты
        """Первичная выдача услуги (``create``)."""
        await self.run_action(usvc, service, acc, ServiceAction.CREATE)

    async def run_action(self, usvc, service, acc, action) -> None:  # noqa: ANN001
        """Синхронное действие (используется legacy/денежными путями)."""
        from models.system_scripts import SystemScriptsModel, resolve_version

        if self.bus is None:
            raise RuntimeError("Lua-выдача недоступна без LuaWorker")
        if not service.lua_script_id:
            raise RuntimeError("у сервиса не задан Lua-скрипт")

        script = await self.s.get(SystemScriptsModel, service.lua_script_id)
        if script is None or not script.is_active or script.kind != ScriptKind.SERVICE:
            raise RuntimeError("Lua-скрипт сервиса неактивен")
        filename, resolved_version, resolved_sha256 = await resolve_version(
            self.s, script, service.lua_script_version
        )

        from sqlalchemy import select

        from models.user_payments import UserPaymentsModel

        payment = None
        current_payment_id = getattr(usvc, "_current_payment_id", None)
        if current_payment_id:
            payment = await self.s.get(UserPaymentsModel, current_payment_id)
        else:
            payment = await self.s.scalar(
                select(UserPaymentsModel)
                .where(UserPaymentsModel.user_svc_id == usvc.id)
                .order_by(UserPaymentsModel.id.desc())
                .limit(1)
            )

        res = await LuaRunner(self.bus).run_service(
            script,
            action,
            acc,
            usvc,
            service,
            payment,
            filename=filename,
            version=resolved_version,
            requested_version=service.lua_script_version,
            script_sha256=resolved_sha256,
        )
        self.apply_action(usvc, action, res, resolved_version)


__all__ = ["LuaService", "PreparedLuaAction"]
