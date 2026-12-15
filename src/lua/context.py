"""Единый сборщик контекста Lua и исполнитель скриптов «под нужным тегом»."""

from __future__ import annotations

import logging
import uuid

from enums import ScriptKind, ServiceAction
from lua.schemas import (
    LuaAuthProvider,
    LuaMeta,
    LuaPayment,
    LuaProvider,
    LuaRequest,
    LuaService,
    LuaTrigger,
    LuaUser,
)
from lua.bus import LuaBus
from services.pricing import unflatten_dot_dict

log = logging.getLogger("saviorbill.lua.context")


def _lua_meta(script) -> dict | None:  # noqa: ANN001 — SystemScriptsModel | None
    """Собрать объект ``ctx.lua`` из модели скрипта (или ``None``)."""
    if script is None:
        return None
    return LuaMeta.from_model(script).model_dump(mode="json")


def build_service_ctx(
    action: str,
    acc,  # noqa: ANN001 — UserModel
    usvc,  # noqa: ANN001 — UserServicesModel
    service,  # noqa: ANN001 — ServiceModel
    payment=None,  # noqa: ANN001 — UserPaymentsModel | None
    script=None,  # noqa: ANN001 — SystemScriptsModel | None
) -> dict:
    """Контекст скрипта услуги.

    :arg action: действие ЖЦ (create/renew/stop/delete/freeze).
    :arg acc: аккаунт-владелец.
    :arg usvc: выданная услуга (данные попадают в ``user.service``).
    :arg service: эталонная услуга.
    :arg payment: платёж, по которому выдана услуга (опционально).
    :arg script: модель шаблона — метаданные и настройки в ``lua.*`` (опционально).
    :return: словарь контекста для Lua.
    """
    service_data = LuaService.from_model(service).model_dump(mode="json")
    if script is not None:
        # После удаления ServiceModel.actions единственный источник —
        # действия, объявленные самим скриптом.
        service_data["actions"] = list(getattr(script, "actions", None) or [])
    order_cfg = getattr(usvc, "order_config", {}) or {}
    effective_settings = (
        getattr(usvc, "effective_settings", None)
        or order_cfg.get("settings")
    )
    if effective_settings is not None:
        service_data["settings"] = effective_settings

    order_form = unflatten_dot_dict(order_cfg.get("form", {}))
    order_data = {
        "amount": str(usvc.price),
        "currency": getattr(service, "currency", "RUB"),
        "tier": order_cfg.get("tier"),
        "group": order_cfg.get("group"),
        "components": order_cfg.get("components"),
        "form": order_form,
    }
    reconfig_ctx = getattr(usvc, "_reconfigure_ctx", None)
    if isinstance(reconfig_ctx, dict):
        order_data["old_config"] = reconfig_ctx.get("old_config")
        order_data["new_config"] = reconfig_ctx.get("new_config")

    operation_id = getattr(usvc, "_operation_id", None)
    if action == ServiceAction.CREATE:
        idem_key = f"usvc:{usvc.id}:create"
    elif operation_id is not None:
        idem_key = f"usvc:{usvc.id}:{action}:op:{operation_id}"
    else:
        idem_key = f"usvc:{usvc.id}:{action}:{uuid.uuid4().hex[:12]}"
    ctx = {
        "action": action,
        "idempotency_key": idem_key,
        "lua": _lua_meta(script),
        "user": LuaUser.from_model(acc, usvc, payment).model_dump(mode="json"),
        "service": service_data,
        "order": order_data,
        "payment": (
            LuaPayment.from_model(payment).model_dump(mode="json")
            if payment is not None
            else None
        ),
    }
    return ctx


def build_payment_ctx(
    action: str,
    acc,  # noqa: ANN001 — UserModel
    payment,  # noqa: ANN001 — UserPaymentsModel
    provider,  # noqa: ANN001 — PaymentProvidersModel
    secrets: dict,
    request: LuaRequest | None = None,
    return_url: str | None = None,
    script=None,  # noqa: ANN001 — SystemScriptsModel | None
) -> dict:
    """Контекст платёжного скрипта.

    :arg action: create/callback/check/refund.
    :arg acc: аккаунт-плательщик.
    :arg payment: платёж.
    :arg provider: провайдер (источник секретов через ``payment.provider``).
    :arg secrets: расшифрованные секреты провайдера.
    :arg request: данные входящего запроса (только для callback).
    :arg return_url: ссылка возврата (для create).
    :arg script: модель шаблона — метаданные и настройки в ``lua.*`` (опционально).
        Секреты провайдера остаются в ``payment.provider_data`` и не конфликтуют
        с ``lua.settings``.
    :return: словарь контекста для Lua.
    """
    prov = LuaProvider.from_model(provider, secrets)
    ctx = {
        "action": action,
        "idempotency_key": f"pay:{getattr(payment, 'id', 0)}:{action}",
        "lua": _lua_meta(script),
        "user": LuaUser.from_model(acc).model_dump(mode="json"),
        "payment": LuaPayment.from_model(
            payment, provider=prov, return_url=return_url
        ).model_dump(mode="json"),
    }
    if request is not None:
        ctx["request"] = request.model_dump(mode="json")
    return ctx


def build_auth_ctx(
    action: str,
    provider,  # noqa: ANN001 — OAuthProvidersModel
    secrets: dict,
    *,
    redirect_uri: str,
    state: str | None = None,
    code: str | None = None,
    nonce: str | None = None,
    expected_nonce: str | None = None,
    request: LuaRequest | None = None,
    script=None,  # noqa: ANN001 — SystemScriptsModel | None
) -> dict:
    """Контекст OAuth-скрипта (action-driven, как у платежей).

    :arg action: start (построить authorize_url) | callback (обмен кода на профиль).
    :arg provider: ORM-провайдер (источник scopes/extra).
    :arg secrets: расшифрованные секреты провайдера (client_id/secret, endpoints).
    :arg redirect_uri: callback-URL нашей системы для этого провайдера.
    :arg state: антифрод-метка (для start — что положить в url; для callback — сверка).
    :arg code: код авторизации от провайдера (только для callback).
    :arg nonce: nonce, сгенерированный платформой (для start — что передать
        провайдеру в authorize-запросе, если скрипт поддерживает OIDC nonce).
    :arg expected_nonce: тот же nonce, восстановленный платформой из Valkey по
        ``state`` (для callback) — скрипт сам решает, сверять ли его с claim
        ``nonce`` из ``id_token`` (не все провайдеры используют OIDC).
    :arg request: данные входящего запроса callback (опционально).
    :arg script: модель шаблона — метаданные и настройки в ``lua.*`` (опционально).
        Секреты провайдера лежат в ``provider.secrets`` и не конфликтуют с
        ``lua.settings``.
    :return: словарь контекста для Lua.
    """
    ctx = {
        "action": action,
        "lua": _lua_meta(script),
        "provider": LuaAuthProvider.from_model(provider, secrets).model_dump(
            mode="json"
        ),
        "redirect_uri": redirect_uri,
        "state": state,
        "code": code,
        "nonce": nonce,
        "expected_nonce": expected_nonce,
    }
    if request is not None:
        ctx["request"] = request.model_dump(mode="json")
    return ctx


def build_email_ctx(
    action: str,
    email_data: dict,
    config: dict | None = None,
    script=None,
) -> dict:  # noqa: ANN001
    """Контекст почтового скрипта (транспорт email).

    :arg action: действие ("send" или "test").
    :arg email_data: словарь {to, subject, body, text, is_html, from_email, from_name}.
    :arg config: параметры транспорта (ключи, endpoint).
    :arg script: модель скрипта — метаданные в ``lua.*``.
    :return: структурированный словарь контекста для Lua.
    """
    return {
        "action": action,
        "lua": _lua_meta(script),
        "email": email_data or {},
        "config": config or {},
    }


def build_trigger_ctx(
    event: str, config: dict, data: dict, script=None
) -> dict:  # noqa: ANN001
    """Контекст триггерного скрипта.

    :arg event: событие-условие.
    :arg config: полная конфигурация действия триггера.
    :arg data: унифицированные данные события (кто/что запустил).
    :arg script: модель шаблона — метаданные и настройки в ``lua.*`` (опционально).
    :return: словарь контекста для Lua.
    """
    ctx = LuaTrigger(event=event, config=config or {}, data=data or {}).model_dump(
        mode="json"
    )
    ctx["lua"] = _lua_meta(script)
    return ctx


class LuaRunner:
    """Исполнитель Lua-скриптов: строит контекст и вызывает LuaWorker под тегом."""

    def __init__(self, bus: LuaBus) -> None:
        self.bus = bus

    @staticmethod
    def _build_ctx_safely(kind: str, builder, *args, **kwargs) -> dict:
        """Собрать контекст, не давая секретам провайдера утечь в лог/traceback.

        ``build_payment_ctx``/``build_auth_ctx`` принимают расшифрованные
        секреты провайдера (``payment.provider.secrets``/OAuth
        client_id/secret) напрямую. Если сборка контекста бросит исключение
        (например, pydantic ``ValidationError``), его сообщение может
        содержать сырые входные значения — включая секреты. Ловим здесь и
        логируем только тип ошибки + вид контекста, не ``str(exc)`` целиком.
        """
        try:
            return builder(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — секреты не должны попасть в лог/ответ
            log.exception(
                "ошибка сборки Lua-контекста kind=%s (%s) — сообщение скрыто, "
                "могло содержать секреты провайдера",
                kind,
                type(exc).__name__,
            )
            raise RuntimeError(f"lua context build failed: {kind}") from None

    async def run(
        self,
        script_filename: str,
        kind: str,
        ctx: dict,
        slug: str | None = None,
        version: int | None = None,
        requested_version: int | None = None,
        script_id: int | None = None,
        script_sha256: str | None = None,
    ) -> dict:
        """Отправить скрипт с контекстом в LuaWorker.

        :arg script_filename: имя файла скрипта относительно LUA_SCRIPTS_DIR.
        :arg kind: класс скрипта (тег), см. :class:`enums.ScriptKind`.
        :arg ctx: собранный контекст.
        :arg slug: slug исполняемого пользовательского скрипта — метка
            ``lua_script_duration_seconds`` (по умолчанию — общий тип задачи
            ``run_script``, без разбивки по конкретным скриптам).
        :return: результат исполнения ({public, private, state, expires_at, …}).
        """
        payload = {"script": script_filename, "kind": kind, "ctx": ctx}
        if version is not None:
            payload["script_version"] = version
        if requested_version is not None:
            payload["requested_version"] = requested_version
        if script_id is not None:
            payload["script_id"] = script_id
        if script_sha256:
            payload["script_sha256"] = script_sha256
        return await self.call_payload(
            payload,
            metric_label=f"run_script:{slug}" if slug else None,
        )

    async def call_payload(
        self, payload: dict, *, metric_label: str | None = None
    ) -> dict:
        """Отправить уже подготовленный payload ``run_script`` в LuaWorker."""
        return await self.bus.call("run_script", payload, metric_label=metric_label)

    async def run_service(
        self, script, action, acc, usvc, service, payment=None, filename=None,
        version=None, requested_version=None, script_sha256=None,
    ) -> dict:  # noqa: ANN001
        """Собрать контекст услуги и исполнить скрипт.

        :arg script: модель скрипта (``SystemScriptsModel``) — источник имени файла
            и данных ``lua.*``/``lua.settings.*``.
        :arg filename: явный путь файла версии (переопределяет ``script.filename``,
            см. :func:`models.system_scripts.resolve_version_filename`).
        :arg script_sha256: sha256 именно разрешённой версии для проверки
            артефакта в LuaWorker (при pin на историческую версию не равен
            ``script.sha256``).
        """
        ctx = build_service_ctx(action, acc, usvc, service, payment, script)
        return await self.run(
            filename or script.filename,
            ScriptKind.SERVICE,
            ctx,
            slug=script.slug,
            version=version,
            script_id=getattr(script, "id", None),
            script_sha256=script_sha256 or getattr(script, "sha256", None),
            requested_version=requested_version,
        )

    async def run_payment(
        self,
        script,  # noqa: ANN001 — SystemScriptsModel
        action,  # noqa: ANN001
        acc,
        payment,
        provider,
        secrets,
        request=None,
        return_url=None,
        filename=None,
        version=None,
        requested_version=None,
        script_sha256=None,
    ) -> dict:
        """Собрать контекст платежа и исполнить скрипт."""
        ctx = self._build_ctx_safely(
            ScriptKind.PAYMENT,
            build_payment_ctx,
            action,
            acc,
            payment,
            provider,
            secrets,
            request,
            return_url,
            script,
        )
        return await self.run(
            filename or script.filename,
            ScriptKind.PAYMENT,
            ctx,
            slug=script.slug,
            version=version,
            script_id=getattr(script, "id", None),
            script_sha256=script_sha256 or getattr(script, "sha256", None),
            requested_version=requested_version,
        )

    async def run_trigger(
        self, script, event: str, config: dict, data: dict, filename=None, version=None,
        requested_version=None, script_sha256=None,
    ) -> dict:  # noqa: ANN001
        """Собрать контекст триггера и исполнить скрипт."""
        ctx = build_trigger_ctx(event, config, data, script)
        return await self.run(
            filename or script.filename,
            ScriptKind.TRIGGER,
            ctx,
            slug=script.slug,
            version=version,
            script_id=getattr(script, "id", None),
            script_sha256=script_sha256 or getattr(script, "sha256", None),
            requested_version=requested_version,
        )

    async def run_auth(
        self,
        script,  # noqa: ANN001 — SystemScriptsModel
        action,  # noqa: ANN001
        provider,  # noqa: ANN001 — OAuthProvidersModel
        secrets,
        *,
        redirect_uri: str,
        state: str | None = None,
        code: str | None = None,
        nonce: str | None = None,
        expected_nonce: str | None = None,
        request=None,
        filename=None,
        version=None,
        requested_version=None,
        script_sha256=None,
    ) -> dict:
        """Собрать контекст OAuth и исполнить скрипт провайдера."""
        ctx = self._build_ctx_safely(
            ScriptKind.AUTH,
            build_auth_ctx,
            action,
            provider,
            secrets,
            redirect_uri=redirect_uri,
            state=state,
            code=code,
            nonce=nonce,
            expected_nonce=expected_nonce,
            request=request,
            script=script,
        )
        return await self.run(
            filename or script.filename,
            ScriptKind.AUTH,
            ctx,
            slug=script.slug,
            version=version,
            script_id=getattr(script, "id", None),
            script_sha256=script_sha256 or getattr(script, "sha256", None),
            requested_version=requested_version,
        )

    async def run_email(
        self,
        script,  # noqa: ANN001 — SystemScriptsModel
        action: str,
        email_data: dict,
        config: dict | None = None,
        *,
        filename=None,
        version=None,
        requested_version=None,
        script_sha256=None,
    ) -> dict:
        """Собрать контекст email и исполнить скрипт почтового транспорта."""
        ctx = build_email_ctx(action, email_data, config, script)
        return await self.run(
            filename or script.filename,
            ScriptKind.EMAIL,
            ctx,
            slug=script.slug,
            version=version,
            script_id=getattr(script, "id", None),
            script_sha256=script_sha256 or getattr(script, "sha256", None),
            requested_version=requested_version,
        )


__all__ = [
    "LuaRunner",
    "build_service_ctx",
    "build_payment_ctx",
    "build_auth_ctx",
    "build_email_ctx",
    "build_trigger_ctx",
]
