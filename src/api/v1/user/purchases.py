"""Платежи текущего пользователя (/api/v1/user/purchases)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from decimal import Decimal, ROUND_HALF_UP

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import AppConfig
from dependencies.auth import get_current_acc
from dependencies.catalog import ServiceMngr, get_service_mngr
from dependencies.db import get_db_session
from dependencies.payment import (
    PayMngr,
    PaymentProvidersMngr,
    get_pay_mngr,
    get_pay_providers_mngr,
)
from dependencies.promo import PromoCodesMngr, get_promo_mngr
from dependencies.rbac import require_perm
from dependencies.ratelimit import LimitKind, rate_limit
from dependencies.triggers import get_dispatcher
from dependencies.usersvc import UserServicesMngr, get_usersvc_mngr
from enums import OperationKind, PayStatus, PayTarget, PriceType, PromoKind
from lifecycle.triggers import TriggerDispatcher, TriggerEvent
from models.user import UserModel
from models.user_payments import UserPaymentsModel
from models.user_services import UserServicesModel
from schemas.page import Page
from schemas.payment_provider import PayProviderPublic
from schemas.payments import PaymentCreate, Payment
from services.account_events import publish_account_event
from services.idempotency_keys import claim_idempotency_key
from services.lifecycle_pricing import assert_renew_allowed, resolve_renew_quote, resolve_upgrade_quote
from services.operations import (
    create_operation,
    enqueue_operation_task,
    latest_operation_for_target,
    publish_operation_updated,
)
from services.trigger_events import enqueue_trigger_event
from services.pricing import (
    apply_discount_with_floor,
    assert_promotions_allowed,
    resolve_service_order,
)
from utils.pagination import PageParams, page_params, paginate
from utils.urls import is_safe_return_url

router = APIRouter()


@router.get(
    "/purchases/providers",
    response_model=list[PayProviderPublic],
    summary="Available payment providers",
    description="Enabled providers available for creating a payment.",
    dependencies=[
        Depends(require_perm("user.purchases.read")),
        Depends(rate_limit("user.purchases.providers", LimitKind.DEFAULT, require_auth=True)),
    ],
)
async def list_pay_providers(
    acc: UserModel = Depends(get_current_acc),
    mngr: PaymentProvidersMngr = Depends(get_pay_providers_mngr),
    pay_mngr: PayMngr = Depends(get_pay_mngr),
) -> list[PayProviderPublic]:
    """Включённые провайдеры (без секретов и служебных полей)."""
    rows = await mngr.list_enabled()
    available_fx: set[str] | None = None
    base_currency = "RUB"
    markup_percent = 0.0
    rate_cache: dict[str, float] = {}
    if pay_mngr.fx is not None:
        try:
            available_fx = await pay_mngr.fx.get_available_currencies()
            base_currency = await pay_mngr.fx.base_currency()
            markup_percent = float(
                await pay_mngr.fx.settings.get_int("billing.fx.markup_percent", 0) or 0
            )
            rate_cache[base_currency] = 1.0
        except Exception:
            available_fx = None

    needed_currencies: set[str] = set()
    for p in rows:
        supported = [p.currency] + [c for c in (p.currencies or []) if c != p.currency]
        if available_fx is not None:
            filtered = [c for c in supported if c.upper() in available_fx]
        else:
            filtered = supported
        for cur in filtered:
            cur_u = cur.strip().upper()
            if cur_u not in rate_cache:
                needed_currencies.add(cur_u)

    if needed_currencies and pay_mngr.fx is not None:
        async def _fetch_rate(cur: str):
            try:
                rate = await asyncio.wait_for(
                    pay_mngr.fx.rate_to_base(cur), timeout=1.5
                )
                return cur, float(rate)
            except Exception:
                return cur, None

        results = await asyncio.gather(*(_fetch_rate(c) for c in needed_currencies))
        for cur, rate in results:
            if rate is not None:
                rate_cache[cur] = rate

    res: list[PayProviderPublic] = []
    for p in rows:
        supported = [p.currency] + [c for c in (p.currencies or []) if c != p.currency]
        if available_fx is not None:
            filtered = [c for c in supported if c.upper() in available_fx]
        else:
            filtered = supported

        prov_rates: dict[str, float] = {}
        for cur in filtered:
            cur_u = cur.strip().upper()
            if cur_u in rate_cache:
                prov_rates[cur_u] = rate_cache[cur_u]

        res.append(
            PayProviderPublic.from_model(
                p,
                available_currencies=filtered,
                fx_rates=prov_rates,
                fx_markup_percent=markup_percent,
            )
        )
    return res


@router.get(
    "/purchases",
    response_model=Page[Payment],
    summary="My payments",
    dependencies=[Depends(require_perm("user.purchases.read"))],
)
async def my_purchases(
    pp: PageParams = Depends(page_params),
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> Page[Payment]:
    """Список платежей текущего пользователя (постранично)."""
    stmt = (
        select(UserPaymentsModel)
        .where(UserPaymentsModel.account_id == acc.id)
        .order_by(UserPaymentsModel.id.desc())
    )
    items, total, has_more = await paginate(
        session, stmt, Payment.from_model, limit=pp.limit, offset=pp.offset
    )
    return Page(
        items=items, total=total, limit=pp.limit, offset=pp.offset, has_more=has_more
    )


@router.get(
    "/purchases/{payment_id}",
    response_model=Payment,
    summary="Get my payment",
    description=(
        "Returns payment state including operation_id for async creation; "
        "poll this endpoint (or account SSE) until payment_url is available."
    ),
    dependencies=[
        Depends(require_perm("user.purchases.read")),
    ],
)
async def get_my_purchase(
    payment_id: int,
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> Payment:
    payment = await session.scalar(
        select(UserPaymentsModel).where(
            UserPaymentsModel.id == payment_id,
            UserPaymentsModel.account_id == acc.id,
        )
    )
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "payment not found")
    op = await latest_operation_for_target(
        session, target_type="payment", target_id=payment.id
    )
    if op is not None:
        payment._operation_id = op.id
    return Payment.from_model(payment)


@router.post(
    "/purchases/create",
    response_model=Payment,
    status_code=status.HTTP_201_CREATED,
    summary="Create payment",
    description=(
        "Creates a pending payment and enqueues provider creation. Returns 201 "
        "with Location; poll GET /user/purchases/{id} (or account SSE) for pay_url. "
        "For `target=service`, service_id is required and the service is delivered "
        "after a successful callback."
    ),
    dependencies=[
        Depends(require_perm("user.purchases.create")),
        Depends(rate_limit("purchases.create", LimitKind.SENSITIVE, require_auth=True)),
    ],
)
async def create_purchase(
    request: Request,
    response: Response,
    body: PaymentCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    acc: UserModel = Depends(get_current_acc),
    pay_mngr: PayMngr = Depends(get_pay_mngr),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
    promo_mngr: PromoCodesMngr = Depends(get_promo_mngr),
    triggers: TriggerDispatcher = Depends(get_dispatcher),
) -> Payment:
    if body.return_url:
        cfg: AppConfig = request.app.state.settings
        allowed = [*cfg.cors_origins_list, cfg.PUBLIC_URL.rstrip("/")]
        if not is_safe_return_url(body.return_url, allowed):
            # Провайдер оплаты доверенный — произвольный абсолютный URL здесь
            # означает open redirect после оплаты.
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "return_url must be a relative path or a project origin",
            )

    idem_row = None
    request_hash = None
    idem_key = None
    if idempotency_key is not None:
        key = idempotency_key.strip()
        if not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", key):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Idempotency-Key must be 8-128 chars: letters, digits, . _ : -",
            )
        idem_key = key
        request_hash = hashlib.sha256(
            json.dumps(
                body.model_dump(mode="json"),
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        idem_row, existing_idem = await claim_idempotency_key(
            pay_mngr.s,
            account_id=acc.id,
            scope="user.purchases.create",
            key=key,
            request_hash=request_hash,
            ttl_sec=request.app.state.settings.IDEMPOTENCY_TTL_SEC,
        )
        if existing_idem is not None:
            if existing_idem.request_hash != request_hash:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Idempotency-Key was already used with a different request",
                )
            if existing_idem.response_payment_id is None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "request with this Idempotency-Key is still being processed",
                )
            existing_payment = await pay_mngr.s.get(
                UserPaymentsModel, existing_idem.response_payment_id
            )
            if existing_payment is None or existing_payment.account_id != acc.id:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND, "payment not found"
                )
            op = await latest_operation_for_target(
                pay_mngr.s, target_type="payment", target_id=existing_payment.id
            )
            if op is not None:
                existing_payment._operation_id = op.id
            response.headers["Location"] = (
                f"/api/v1/user/purchases/{existing_payment.id}"
            )
            return Payment.from_model(existing_payment)

    user_svc_id: int | None = None
    # Авторитетная сумма: для услуги — только server-side service.price
    # (body.amount для target=service запрещён самой схемой); для
    # пополнения баланса — то, что прислал клиент (в базовой валюте инстанса).
    amount = body.amount

    if body.target == PayTarget.SERVICE:
        if not body.service_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "service_id is required for target=service"
            )
        service = await svc_mngr.get_active(body.service_id)
        resolved = resolve_service_order(
            service,
            custom_amount=body.custom_amount,
            tier_code=body.tier_code,
            components=body.components,
            form=body.form,
        )
        base_price = resolved.price

        discount = Decimal("0")
        promo_id: int | None = None
        promo_obj = None
        if body.promocode:
            assert_promotions_allowed(service)
            promo_obj = await promo_mngr.load_valid(
                body.promocode,
                acc,
                service_id=service.id,
                allow_reserved=True,
            )
            catalog = await promo_mngr.catalog_of(promo_obj)
            if catalog.kind != PromoKind.DISCOUNT:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "promo code is not a discount code",
                )
            discount = promo_mngr.discount_for(catalog, service, base_price=base_price)
            promo_id = promo_obj.id

        amount = apply_discount_with_floor(
            service, resolved, discount, custom_amount=body.custom_amount
        )
        if amount <= Decimal("0"):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "service is fully discounted by promo code, order it via /api/v1/user/services/create",
            )

        # Если уже есть неоплаченный счёт на эту услугу с тем же провайдером, валютой и конфигурацией — возвращаем его
        expected_base_amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        expected_order_config = dict(resolved.order_config)
        expected_order_config["settings"] = resolved.effective_settings

        stmt = (
            select(UserPaymentsModel, UserServicesModel)
            .join(UserServicesModel, UserPaymentsModel.user_svc_id == UserServicesModel.id)
            .where(
                UserPaymentsModel.account_id == acc.id,
                UserPaymentsModel.status == PayStatus.PENDING,
                UserPaymentsModel.target == PayTarget.SERVICE,
                UserPaymentsModel.provider == body.provider,
                UserPaymentsModel.base_amount == expected_base_amount,
                UserServicesModel.service_id == service.id,
            )
            .order_by(UserPaymentsModel.id.desc())
            .limit(10)
        )
        if body.currency:
            stmt = stmt.where(UserPaymentsModel.currency == body.currency.strip().upper())

        existing_pending = None
        for cand_pay, cand_usvc in (await pay_mngr.s.execute(stmt)).all():
            if (
                cand_usvc.order_config == expected_order_config
                and (cand_usvc.private_data or {}).get("promocode_id") == promo_id
            ):
                existing_pending = cand_pay
                break
        if existing_pending is not None:
            if idem_row is not None:
                idem_row.response_payment_id = existing_pending.id
                await pay_mngr.s.commit()
            op = await latest_operation_for_target(
                pay_mngr.s, target_type="payment", target_id=existing_pending.id
            )
            if op is not None:
                existing_pending._operation_id = op.id
            response.headers["Location"] = (
                f"/api/v1/user/purchases/{existing_pending.id}"
            )
            return Payment.from_model(existing_pending)

        # Создаём отложенную выдачу (без списания/доставки — доставит колбэк).
        usvc = await usvc_mngr.create(
            acc,
            service,
            discount=discount,
            custom_amount=body.custom_amount,
            tier_code=body.tier_code,
            components=body.components,
            form=body.form,
            charge=False,
            deliver=False,
        )
        if promo_id is not None:
            # Погашение кода фиксируется только при подтверждённой оплате
            # (см. PayMngr._settle) — здесь только помечаем, каким кодом
            # оплата будет погашена, и держим квоту резервом до TTL.
            usvc.private_data = {**(usvc.private_data or {}), "promocode_id": promo_id}
            await promo_mngr.reserve(
                promo_obj,
                acc,
                usvc.id,
                ttl_sec=request.app.state.settings.PROMO_RESERVATION_TTL_SEC,
            )
        user_svc_id = usvc.id

    renew_meta: dict | None = None
    if body.target == PayTarget.RENEW:
        usvc = await pay_mngr.s.scalar(
            select(UserServicesModel).where(
                UserServicesModel.id == body.user_svc_id,
                UserServicesModel.account_id == acc.id,
            )
        )
        if usvc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
        service = await svc_mngr.s.get(
            type(usvc).service.property.mapper.class_, usvc.service_id
        )
        if service is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog service not found")
        quote = resolve_renew_quote(
            usvc,
            service,
            tier_code=body.tier_code,
            components=body.components,
        )
        assert_renew_allowed(usvc, service, duration_sec=quote.duration)

        discount = Decimal("0")
        promo_id = None
        promo_obj = None
        if body.promocode:
            assert_promotions_allowed(service)
            promo_obj = await promo_mngr.load_valid(
                body.promocode,
                acc,
                service_id=service.id,
                order_id=usvc.id,
            )
            catalog = await promo_mngr.catalog_of(promo_obj)
            if catalog.kind != PromoKind.DISCOUNT:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "promo code is not a discount code",
                )
            discount = promo_mngr.discount_for(catalog, service, base_price=quote.price)
            promo_id = promo_obj.id

        amount = apply_discount_with_floor(service, quote.resolved, discount)
        if amount <= Decimal("0"):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "renewal is fully discounted, renew it via /api/v1/user/services/{id}/renew",
            )
        user_svc_id = usvc.id
        renew_meta = {
            "period": quote.duration,
            "price": str(quote.price),
            "promocode_id": promo_id,
            "config_changed": quote.config_changed,
            "target_config": (
                {**quote.resolved.order_config, "settings": quote.resolved.effective_settings}
                if quote.config_changed
                else None
            ),
        }
        if promo_obj is not None:
            await promo_mngr.reserve(
                promo_obj,
                acc,
                usvc.id,
                ttl_sec=request.app.state.settings.PROMO_RESERVATION_TTL_SEC,
            )

    upgrade_meta: dict | None = None
    if body.target == PayTarget.UPGRADE:
        usvc = await pay_mngr.s.scalar(
            select(UserServicesModel).where(
                UserServicesModel.id == body.user_svc_id,
                UserServicesModel.account_id == acc.id,
            )
        )
        if usvc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
        service = await svc_mngr.s.get(
            type(usvc).service.property.mapper.class_, usvc.service_id
        )
        if service is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog service not found")
        quote = resolve_upgrade_quote(
            usvc,
            service,
            tier_code=body.tier_code,
            components=body.components,
        )
        discount = Decimal("0")
        promo_id = None
        promo_obj = None
        if body.promocode:
            assert_promotions_allowed(service)
            promo_obj = await promo_mngr.load_valid(
                body.promocode,
                acc,
                service_id=service.id,
                order_id=usvc.id,
            )
            catalog = await promo_mngr.catalog_of(promo_obj)
            if catalog.kind != PromoKind.DISCOUNT:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "promo code is not a discount code")
            discount = promo_mngr.discount_for(catalog, service, base_price=quote.delta_price)
            promo_id = promo_obj.id
        amount = max(Decimal("0.00"), quote.delta_price - discount)
        if amount <= Decimal("0"):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "upgrade has zero delta, apply it via /api/v1/user/services/{id}/upgrade",
            )
        user_svc_id = usvc.id
        upgrade_meta = {
            "new_price": str(quote.new_price),
            "old_price": str(usvc.price),
            "old_config": dict(usvc.order_config or {}),
            "promocode_id": promo_id,
            "new_config": {**quote.resolved.order_config, "settings": quote.resolved.effective_settings},
        }
        if promo_obj is not None:
            await promo_mngr.reserve(
                promo_obj,
                acc,
                usvc.id,
                ttl_sec=request.app.state.settings.PROMO_RESERVATION_TTL_SEC,
            )

    effective_return_url = body.return_url
    if user_svc_id is not None:
        if effective_return_url:
            if "{order_id}" in effective_return_url:
                effective_return_url = effective_return_url.replace("{order_id}", str(user_svc_id))
            elif effective_return_url.rstrip("/").endswith("/profile/services"):
                effective_return_url = f"{effective_return_url.rstrip('/')}/{user_svc_id}"
        else:
            cfg: AppConfig = request.app.state.settings
            effective_return_url = f"{cfg.PUBLIC_URL.rstrip('/')}/profile/services/{user_svc_id}"

    payment = await pay_mngr.create_pending(
        acc,
        amount,
        body.provider,
        target=body.target,
        user_svc_id=user_svc_id,
        currency=body.currency,
        amount_in_payment_currency=body.amount_in_payment_currency,
    )
    if renew_meta is not None:
        payment.private_data = {**(payment.private_data or {}), "renew": renew_meta}
    if upgrade_meta is not None:
        payment.private_data = {**(payment.private_data or {}), "upgrade": upgrade_meta}
    op, created = await create_operation(
        pay_mngr.s,
        account_id=acc.id,
        actor_id=acc.id,
        kind=OperationKind.PAYMENT_CREATE,
        target_type="payment",
        target_id=payment.id,
        request_payload={"return_url": effective_return_url},
        idempotency_key=idem_key,
        request_hash=request_hash,
    )
    if created:
        await enqueue_operation_task(
            pay_mngr.s, op, payload={"payment_id": payment.id}
        )
    if idem_row is not None:
        idem_row.response_payment_id = payment.id
    if body.target == PayTarget.SERVICE and user_svc_id:
        await enqueue_trigger_event(
            pay_mngr.s,
            TriggerEvent.ORDER_CREATED,
            {
                "order": {
                    "id": user_svc_id,
                    "service_id": body.service_id,
                    "via": "payment",
                },
                "user": {"id": acc.id, "login": acc.login},
            },
            event_id=f"order:{user_svc_id}:created",
        )
    await pay_mngr.s.commit()
    payment._operation_id = op.id
    response.headers["Location"] = f"/api/v1/user/purchases/{payment.id}"
    await publish_operation_updated(request.app.state.valkey, op)
    await publish_account_event(
        request.app.state.valkey,
        acc.id,
        "payment.updated",
        {
            "payment_id": payment.id,
            "status": payment.status,
            "target": payment.target,
            "user_svc_id": payment.user_svc_id,
            "payment_url": None,
            "operation_id": op.id,
        },
    )
    if body.target == PayTarget.SERVICE and user_svc_id:
        await publish_account_event(
            request.app.state.valkey,
            acc.id,
            "order.created",
            {
                "order_id": user_svc_id,
                "service_id": body.service_id,
                "status": "pending",
                "via": "payment",
            },
        )
    return Payment.from_model(payment)


__all__ = ["router"]
