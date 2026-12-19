"""Шина Python ↔ LuaWorker поверх Redis Streams (Valkey)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

import valkey.asyncio as valkey

from utils.datetime_utils import timestamp_now
from telemetry.task_log import TaskLog
from telemetry.otel import inject_carrier
from telemetry.metrics import bus_signature_rejected_total, lua_script_duration_seconds
from security.sec.bus_sign import sign_fields, verify_fields

log = logging.getLogger("saviorbill.luabus")

# Максимальная длина текста ошибки, попадающего в лог/tasklog.
# Ошибка скрипта — это `tostring(err)` из Lua, полностью под контролем автора
# скрипта; обрезка — защита в глубину на случай, если скрипт по ошибке
# подставит в текст исключения секрет/токен целиком, а не только факт ошибки.
_MAX_DETAIL_LEN = 300


def _safe_detail(text: str) -> str:
    """Обрезать текст ошибки до безопасной длины перед логированием."""
    if len(text) <= _MAX_DETAIL_LEN:
        return text
    return text[:_MAX_DETAIL_LEN] + "…[truncated]"


class LuaError(RuntimeError):
    """LuaWorker вернул ошибку или не ответил вовремя."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        lua_cid: str | None = None,
        logs: list | None = None,
        diagnostics: dict | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.lua_cid = lua_cid
        self.logs = list(logs) if isinstance(logs, list) else []
        self.diagnostics = diagnostics if isinstance(diagnostics, dict) else None
        self.reason = reason


class LuaBus:
    """Клиент шины задач для LuaWorker."""

    def __init__(
        self,
        vk: valkey.Valkey,
        task_stream: str,
        default_timeout: int = 30,
        max_retries: int = 0,
        retry_backoff: float = 0,
        task_stream_maxlen: int = 10_000,
        task_log: TaskLog | None = None,
        signing_key: str = "",
        memory_warn_mb: int | None = None,
        diagnostics_sink=None,  # noqa: ANN001 - async callable(dict) | None
    ) -> None:
        self.vk = vk
        self.task_stream = task_stream
        self.default_timeout = default_timeout
        # Мягкий таймаут + повторные попытки при таймауте/временной ошибке
        # воркера — изоляция CPU/памяти внутри
        # воркера сознательно оставлена администратору инсталляции.
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        # Приблизительный потолок длины стрима задач.
        self.task_stream_maxlen = task_stream_maxlen
        # Журнал фактов о тасках (может отсутствовать — например, в тестах);
        # без него LuaBus работает как раньше, просто без записи в tasklog:lua.
        self.task_log = task_log
        # HMAC-ключ подписи lua:tasks. Пустой —
        # подпись отключена (dev/тесты без настроенного BUS_SIGNING_KEY).
        self.signing_key = signing_key
        # Порог памяти Lua-скрипта (МБ), прокидывается в подписанной задаче.
        self.memory_warn_mb = memory_warn_mb
        # Колбэк сохранения диагностического дампа формата A.
        self.diagnostics_sink = diagnostics_sink

    async def _save_diagnostics(self, diagnostics: dict | None) -> bool:
        if not isinstance(diagnostics, dict) or self.diagnostics_sink is None:
            return False
        try:
            res = self.diagnostics_sink(diagnostics)
            if hasattr(res, "__await__"):
                await res
            return True
        except Exception:  # noqa: BLE001 - диагностика не должна ломать задачу
            log.exception("LuaBus: failed to persist Lua diagnostics")
            return False

    async def _call_once(
        self, kind: str, payload: dict | None, timeout: int, metric_label: str
    ) -> dict:
        """Одна попытка: отправить задачу и дождаться результата."""
        with lua_script_duration_seconds.labels(slug=metric_label).time():
            return await self._call_once_timed(kind, payload, timeout)

    async def _call_once_timed(self, kind: str, payload: dict | None, timeout: int) -> dict:
        started = time.monotonic()
        cid = uuid.uuid4().hex
        resp_key = f"lua:resp:{cid}"
        deadline = timestamp_now() + timeout
        provenance = self._provenance(payload)

        task_map = {
            "cid": cid,
            "kind": kind,
            "payload": json.dumps(payload or {}),
            "resp_key": resp_key,
            "deadline_ms": str(int(deadline * 1000)),
        }
        if self.memory_warn_mb:
            task_map["memory_warn_mb"] = str(int(self.memory_warn_mb))
        task_fields = sign_fields(
            self.signing_key,
            inject_carrier(task_map),
        )
        await self.vk.xadd(
            self.task_stream,
            task_fields,
        )
        if self.task_log:
            await self.task_log.record(
                kind="lua", op=kind, token_or_cid=cid, state="sent", meta=provenance
            )

        while True:
            remain = deadline - timestamp_now()
            if remain <= 0:
                if self.task_log:
                    await self.task_log.record(
                        kind="lua",
                        op=kind,
                        token_or_cid=cid,
                        state="error",
                        detail="timeout",
                        meta={**(provenance or {}), "duration_ms": round((time.monotonic() - started) * 1000)},
                    )
                raise LuaError(f"таймаут ожидания ответа LuaWorker (cid={cid})")

            item = await self.vk.blpop(
                [resp_key], timeout=max(1, min(int(remain) or 1, 5))
            )
            if not item or len(item) < 2:
                continue
            raw = item[1]
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            try:
                fields = json.loads(raw)
            except (TypeError, ValueError):
                log.warning("LuaBus: некорректный JSON ответа cid=%s", cid)
                await self._delete_key(resp_key)
                continue
            if not isinstance(fields, dict):
                await self._delete_key(resp_key)
                continue
            if fields.get("cid") != cid:
                # Чужой ответ в нашем персональном списке: игнорируем и читаем
                # следующий, не удаляя ключ (за ним может лежать наш ответ).
                continue
            if not verify_fields(self.signing_key, fields):
                bus_signature_rejected_total.labels(bus="lua").inc()
                log.warning(
                    "LuaBus: ответ cid=%s отклонён — неверная подпись",
                    cid,
                )
                await self._delete_key(resp_key)
                continue

            try:
                data = json.loads(fields.get("data") or "null")
            except (TypeError, ValueError):
                await self._delete_key(resp_key)
                raise LuaError("некорректный JSON в ответе LuaWorker")
            await self._delete_key(resp_key)

            if fields.get("ok") == "1":
                result = data if isinstance(data, dict) else {"result": data}
                logs = (
                    list(result.get("logs"))
                    if isinstance(result, dict) and isinstance(result.get("logs"), list)
                    else []
                )
                diagnostics = (
                    result.get("diagnostics")
                    if isinstance(result, dict)
                    and isinstance(result.get("diagnostics"), dict)
                    else None
                )
                if diagnostics is not None:
                    await self._save_diagnostics(diagnostics)
                if kind == "run_script" and isinstance(result, dict):
                    result["_lua_cid"] = cid
                if self.task_log:
                    meta = {
                        **(provenance or {}),
                        "duration_ms": round((time.monotonic() - started) * 1000),
                        "outcome": "success",
                        "lua_cid": cid,
                    }
                    if logs:
                        meta["log_count"] = len(logs)
                    await self.task_log.record(
                        kind="lua",
                        op=kind,
                        token_or_cid=cid,
                        state="ok",
                        meta=meta,
                        logs=logs,
                    )
                return result
            retryable = False
            logs: list = []
            diagnostics = None
            reason: str | None = None
            if isinstance(data, dict):
                retryable = bool(data.get("retryable"))
                detail = _safe_detail(str(data.get("error") or data))
                if isinstance(data.get("logs"), list):
                    logs = list(data["logs"])
                if isinstance(data.get("diagnostics"), dict):
                    diagnostics = data["diagnostics"]
                if data.get("reason") is not None:
                    reason = str(data.get("reason"))
            else:
                detail = _safe_detail(str(data))
            memory_warn = reason == "memory_threshold"
            if memory_warn:
                detail = _safe_detail(
                    f"{detail} (warning: скрипт использует много памяти, "
                    "рекомендуется оптимизация)"
                )
            diag_saved = False
            if diagnostics is not None:
                diag_saved = await self._save_diagnostics(diagnostics)
            if self.task_log:
                meta = {
                    **(provenance or {}),
                    "duration_ms": round((time.monotonic() - started) * 1000),
                    "outcome": "error",
                    "error_class": "lua_error",
                    "retryable": retryable,
                    "lua_cid": cid,
                }
                if logs:
                    meta["log_count"] = len(logs)
                if reason is not None:
                    meta["reason"] = reason
                if diagnostics is not None:
                    meta["diagnostics_saved"] = diag_saved
                if memory_warn:
                    meta["memory_warn"] = True
                    meta["warning"] = (
                        "скрипт использует много памяти, рекомендуется оптимизация"
                    )
                await self.task_log.record(
                    kind="lua",
                    op=kind,
                    token_or_cid=cid,
                    state="error",
                    detail=detail,
                    meta=meta,
                    logs=logs,
                )
            raise LuaError(
                detail,
                retryable=retryable,
                lua_cid=cid,
                logs=logs,
                diagnostics=diagnostics,
                reason=reason,
            )

    async def _delete_key(self, key: str) -> None:
        try:
            await self.vk.delete(key)
        except Exception:
            log.debug("LuaBus: failed to delete response key %s", key, exc_info=True)

    @staticmethod
    def _provenance(payload: dict | None) -> dict | None:
        """Return safe script identity metadata for the operational task log."""
        if not payload or not payload.get("script"):
            return None
        result = {"script": str(payload["script"])}
        for key in ("script_id", "script_version", "requested_version"):
            if payload.get(key) is not None:
                result[key] = int(payload[key])
        if payload.get("script_sha256"):
            result["script_sha256"] = str(payload["script_sha256"])
        ctx = payload.get("ctx") or {}
        if ctx.get("action"):
            result["action"] = str(ctx["action"])
        for key in ("payment_id", "service_id", "trigger_id", "correlation_id"):
            if ctx.get(key) is not None:
                result[key] = str(ctx[key])
        return result

    async def call(
        self,
        kind: str,
        payload: dict | None = None,
        timeout: int | None = None,
        metric_label: str | None = None,
    ) -> dict:
        """Отправить задачу и дождаться результата (с ретраями при таймауте).

        :arg kind: тип задачи для воркера (диспетчеризация в handlers.dispatch).
        :arg payload: произвольная структура данных, прокидывается в Lua.
        :arg metric_label: метка ``lua_script_duration_seconds{slug=...}``
            (по умолчанию — ``kind``). Позволяет размечать метрику фактическим
            slug'ом исполняемого пользовательского скрипта, а не общим типом
            задачи (см. :meth:`lua.context.LuaRunner.run`).
        :raises LuaError: при ошибке исполнения либо таймауте последней попытки.
        """
        eff_timeout = timeout or self.default_timeout
        label = metric_label or kind
        attempts = max(1, self.max_retries + 1)
        last_exc: LuaError | None = None
        for attempt in range(1, attempts + 1):
            try:
                return await self._call_once(kind, payload, eff_timeout, label)
            except LuaError as exc:
                last_exc = exc
                if attempt >= attempts or not exc.retryable:
                    break
                log.warning(
                    "LuaBus: попытка %s/%s для %r не удалась (%s), повтор через %ss",
                    attempt,
                    attempts,
                    kind,
                    exc,
                    self.retry_backoff,
                )
                if self.retry_backoff:
                    await asyncio.sleep(self.retry_backoff)
        assert last_exc is not None  # attempts >= 1, цикл всегда выполняется
        raise last_exc

    async def submit(self, kind: str, payload: dict | None = None) -> str:
        """Опубликовать задачу без ожидания ответа (fire-and-forget). Возвращает cid."""
        cid = uuid.uuid4().hex
        task_fields = sign_fields(
            self.signing_key,
            inject_carrier(
                {"cid": cid, "kind": kind, "payload": json.dumps(payload or {})}
            ),
        )
        await self.vk.xadd(
            self.task_stream,
            task_fields,
        )
        if self.task_log:
            # fire-and-forget: ответа не ждём никогда, пишем только "sent".
            await self.task_log.record(
                kind="lua", op=kind, token_or_cid=cid, state="sent"
            )
        return cid


__all__ = ["LuaBus", "LuaError"]
