"""Middleware сквозного отслеживания запросов (Trace ID), проверки банов и логирования ошибок."""

from __future__ import annotations

import logging
import time
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sqlalchemy.exc import TimeoutError as SATimeoutError

from services.error_logger import log_request_error
from services.security_monitor import is_ip_banned, ban_ip
from telemetry.metrics import db_pool_timeouts_total
from utils.request_context import current_trace_id_ctx, generate_trace_id

log = logging.getLogger("saviorbill.tracker")


def _extract_user_telemetry(request: Request) -> tuple[int | None, str | None, str | None]:
    """Безопасно извлечь (id, login, role_name) из ``request.state`` или токена запроса."""
    snapshot = getattr(request.state, "user_snapshot", None)
    if isinstance(snapshot, tuple) and len(snapshot) == 3 and snapshot[0] is not None:
        return snapshot
    user = getattr(request.state, "user", None)
    if user:
        role = getattr(user, "role", None)
        return (
            getattr(user, "id", None),
            getattr(user, "login", None),
            getattr(role, "name", None) if role else None,
        )

    app_token = request.headers.get("x-app-token")
    if app_token:
        parts = app_token.split("_")
        tag = parts[2] if len(parts) >= 3 else "token"
        return (None, f"app:{tag}", "app_token")

    return None, None, None


class RequestTrackerMiddleware:
    """Сквозной трекер запросов (pure ASGI, без оверхеда BaseHTTPMiddleware)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._last_pool_timeout_log = 0.0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start_time = time.perf_counter()
        request = Request(scope)

        # 1. Извлечение или генерация стандартного 32-hex trace_id
        trace_id: str | None = None
        raw_header = (
            request.headers.get("x-trace-id")
            or request.headers.get("x-request-id")
        )
        if raw_header and len(raw_header) == 32:
            trace_id = raw_header

        # Если передан W3C traceparent (version-traceid-parentid-flags)
        traceparent = request.headers.get("traceparent")
        if traceparent:
            parts = traceparent.split("-")
            if len(parts) >= 2 and len(parts[1]) == 32:
                trace_id = parts[1]

        if not trace_id:
            trace_id = generate_trace_id()

        request.state.trace_id = trace_id
        token = current_trace_id_ctx.set(trace_id)

        try:
            # 1.1. Защита от OOM DoS: проверка размера тела запроса (лимит 16MB)
            content_length = request.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > 16 * 1024 * 1024:
                resp = JSONResponse(
                    status_code=413,
                    content={"detail": "Payload too large (limit: 16MB)", "trace_id": trace_id},
                    headers={"X-Trace-Id": trace_id},
                )
                await resp(scope, receive, send)
                return

            client_ip = request.client.host if request.client else "unknown"
            user_agent = request.headers.get("user-agent", "")
            referer = request.headers.get("referer", "")
            query_params = str(request.url.query) if request.url.query else ""

            # 2. Проверка временного бана IP (если Valkey инициализирован)
            app = scope.get("app")
            vk = getattr(getattr(app, "state", None), "valkey", None)
            if vk is not None and not request.url.path.startswith("/api/health"):
                banned, reason, ttl = await is_ip_banned(vk, client_ip)
                if banned:
                    resp = JSONResponse(
                        status_code=403,
                        content={
                            "detail": f"IP адрес временно заблокирован: {reason}",
                            "trace_id": trace_id,
                            "ttl_remaining_sec": ttl,
                        },
                        headers={"X-Trace-Id": trace_id, "Retry-After": str(ttl or 60)},
                    )
                    await resp(scope, receive, send)
                    return

            # 3. Выполнение основного обработчика запроса
            status_code = 200
            response_started = False

            async def send_wrapper(message: Message) -> None:
                nonlocal status_code, response_started
                if message["type"] == "http.response.start":
                    status_code = message["status"]
                    response_started = True
                    headers = MutableHeaders(scope=message)
                    headers["X-Trace-Id"] = trace_id
                await send(message)

            try:
                await self.app(scope, receive, send_wrapper)
            except SATimeoutError as exc:
                if response_started:
                    raise
                duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
                db_pool_timeouts_total.inc()
                now_mono = time.monotonic()
                if now_mono - self._last_pool_timeout_log >= 5.0:
                    self._last_pool_timeout_log = now_mono
                    log.warning(
                        "database pool timeout: %s %s (%s) after %.1fms",
                        request.method,
                        request.url.path,
                        type(exc).__name__,
                        duration_ms,
                    )
                    if vk is not None:
                        user_id, user_login, user_role = _extract_user_telemetry(request)
                        await log_request_error(
                            vk,
                            status_code=503,
                            path=request.url.path,
                            method=request.method,
                            client_ip=client_ip,
                            error_detail="database pool timeout",
                            query_params=query_params,
                            duration_ms=duration_ms,
                            user_agent=user_agent,
                            referer=referer,
                            user_id=user_id,
                            user_login=user_login,
                            user_role=user_role,
                            exception_type=type(exc).__name__,
                            trace_id=trace_id,
                        )
                resp = JSONResponse(
                    status_code=503,
                    content={
                        "detail": "database is temporarily overloaded, retry later",
                        "trace_id": trace_id,
                    },
                    headers={
                        "X-Trace-Id": trace_id,
                        "Retry-After": "1",
                    },
                )
                await resp(scope, receive, send)
                return
            except Exception as exc:
                duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
                if vk is not None:
                    user_id, user_login, user_role = _extract_user_telemetry(request)
                    await log_request_error(
                        vk,
                        status_code=500,
                        path=request.url.path,
                        method=request.method,
                        client_ip=client_ip,
                        error_detail=str(exc) or "Internal Server Error",
                        query_params=query_params,
                        duration_ms=duration_ms,
                        user_agent=user_agent,
                        referer=referer,
                        user_id=user_id,
                        user_login=user_login,
                        user_role=user_role,
                        exception_type=type(exc).__name__,
                        trace_id=trace_id,
                    )
                raise

            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)

            # 4. Логирование ответов с ошибками для API
            if status_code >= 400 and vk is not None and request.url.path.startswith("/api/"):
                user_id, user_login, user_role = _extract_user_telemetry(request)
                detail = f"HTTP {status_code}"
                await log_request_error(
                    vk,
                    status_code=status_code,
                    path=request.url.path,
                    method=request.method,
                    client_ip=client_ip,
                    error_detail=detail,
                    query_params=query_params,
                    duration_ms=duration_ms,
                    user_agent=user_agent,
                    referer=referer,
                    user_id=user_id,
                    user_login=user_login,
                    user_role=user_role,
                    exception_type=None,
                    trace_id=trace_id,
                )

                # 5. Защита от сканеров уязвимостей (404 Error-Rate Throttling)
                # Обычный пользователь генерирует 0-2 ошибки 404; боты-сканеры (DirBuster, Nikto) генерируют 25+
                if status_code == 404:
                    try:
                        scan_key = f"security:scan_404:{client_ip}"
                        cnt = await vk.incr(scan_key)
                        if cnt == 1:
                            await vk.expire(scan_key, 60)
                        if cnt >= 25:
                            await ban_ip(
                                vk,
                                ip=client_ip,
                                duration_sec=900,
                                reason="Аномальное сканирование API: 25+ ошибок 404 за 60с (DirBuster/Bot scan)",
                                trace_id=trace_id,
                            )
                    except Exception as err:
                        log.warning("error tracking 404 scan counter: %s", err)
        finally:
            current_trace_id_ctx.reset(token)


__all__ = ["RequestTrackerMiddleware"]
