from __future__ import annotations

"""Выданные услуги текущего пользователя (/api/v1/user/services)."""

import hashlib
import json
import logging
import re

logger = logging.getLogger(__name__)

from decimal import Decimal

import valkey.asyncio as valkey
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from sqlalchemy import Text, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, noload

from dependencies.auth import get_current_acc
from dependencies.catalog import ServiceMngr, get_service_mngr
from dependencies.db import get_db_session
from dependencies.email import get_email_sender
from dependencies.promo import PromoCodesMngr, get_promo_mngr
from dependencies.rbac import require_perm
from dependencies.ratelimit import LimitKind, rate_limit
from dependencies.sec import make_secbox
from dependencies.usersvc import UserServicesMngr, get_usersvc_mngr
from dependencies.valkey import get_valkey_client
from enums import Delivery, OperationKind, UsvcStatus, PromoKind, ServiceAction
from lifecycle.notifications import EmailSender
from lifecycle.triggers import TriggerEvent
from models.service import ServiceModel
from models.user import UserModel
from models.user_services import UserServicesModel
from schemas.manifest import CustomActionVerify
from schemas.operations import Operation
from schemas.orders import (
    OrderCreate,
    Order,
    OrderActionRequest,
    OrderActionChallengeRequest,
    OrderAutoRenewRequest,
    OrderRenewRequest,
    OrderUpgradeRequest,
)
from schemas.page import Page
from services.account import lock_account
from services.audit import audit
from services.lifecycle_pricing import assert_renew_allowed, resolve_renew_quote, resolve_upgrade_quote
from services.pricing import apply_discount_with_floor, assert_promotions_allowed, resolve_service_order
from services.account_events import publish_account_event
from services.idempotency_keys import claim_idempotency_key
from services.operations import (
    create_operation,
    enqueue_operation_task,
    find_operation_by_idempotency,
    hash_operation_request,
    latest_operation_for_target,
    publish_operation_updated,
)
from services.scheduler_outbox import cancel_auto_renew, schedule_delivery
from services.trigger_events import enqueue_trigger_event
from services.step_up import request_email_challenge, verify_step_up
from utils.datetime_utils import utc_now
from utils.pagination import PageParams, page_params, paginate

router = APIRouter()


@router.get(
    "/services",
    response_model=Page[Order],
    summary="My services",
    dependencies=[Depends(require_perm("user.services.read"))],
)
async def my_services(
    pp: PageParams = Depends(page_params),
    q: str | None = Query(
        default=None,
        max_length=128,
        description="Search by service name, order ID, or issued content",
    ),
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> Page[Order]:
    """Список выданных пользователю услуг (постранично, с опциональным поиском)."""
    stmt = select(UserServicesModel).where(UserServicesModel.account_id == acc.id)
    search = q.strip() if q else ""
    if search:
        pattern = f"%{search}%"
        conditions = [
            UserServicesModel.service.has(ServiceModel.name.ilike(pattern)),
            cast(UserServicesModel.public_data, Text).ilike(pattern),
            cast(UserServicesModel.order_config, Text).ilike(pattern),
        ]
        if search.isdigit():
            conditions.append(UserServicesModel.id == int(search))
        stmt = stmt.where(or_(*conditions))
    stmt = stmt.order_by(UserServicesModel.id.desc())
    items, total, has_more = await paginate(
        session, stmt, Order.from_model, limit=pp.limit, offset=pp.offset
    )
    return Page(
        items=items, total=total, limit=pp.limit, offset=pp.offset, has_more=has_more
    )


@router.get(
    "/services/{service_id}",
    response_model=Order,
    summary="Get user service by ID",
    dependencies=[Depends(require_perm("user.services.read"))],
)
async def get_user_service_by_id(
    service_id: int,
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> Order:
    """Получить данные конкретного заказа/услуги пользователя по ID."""
    usvc = await session.scalar(
        select(UserServicesModel)
        .options(
            joinedload(UserServicesModel.service).noload(ServiceModel.attachments)
        )
        .where(
            UserServicesModel.id == service_id,
            UserServicesModel.account_id == acc.id,
        )
    )
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
    op = await latest_operation_for_target(
        session, target_type="user_service", target_id=usvc.id
    )
    if op is not None:
        usvc._operation_id = op.id
    return Order.from_model(usvc)


@router.post(
    "/services/create",
    response_model=Order,
    status_code=status.HTTP_201_CREATED,
    summary="Buy service from balance",
    description=(
        "Charges the service price from balance and enqueues asynchronous delivery. "
        "Returns 201 with the order in pending; poll the service order for completion. "
        "Use `/user/purchases/create` to pay via a provider."
    ),
    dependencies=[
        Depends(require_perm("user.services.create")),
        Depends(rate_limit("services.create", LimitKind.SENSITIVE, require_auth=True)),
    ],
)
async def create_service(
    body: OrderCreate,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    acc: UserModel = Depends(get_current_acc),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
    promo_mngr: PromoCodesMngr = Depends(get_promo_mngr),
) -> Order:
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
        idem_row, existing = await claim_idempotency_key(
            usvc_mngr.s,
            account_id=acc.id,
            scope="user.services.create",
            key=key,
            request_hash=request_hash,
            ttl_sec=request.app.state.settings.IDEMPOTENCY_TTL_SEC,
        )
        if existing is not None:
            if existing.request_hash != request_hash:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Idempotency-Key was already used with a different request",
                )
            if existing.response_order_id is None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "request with this Idempotency-Key is still being processed",
                )
            existing_usvc = await usvc_mngr.s.get(
                UserServicesModel, existing.response_order_id
            )
            if existing_usvc is None or existing_usvc.account_id != acc.id:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND, "service order not found"
                )
            op = await latest_operation_for_target(
                usvc_mngr.s,
                target_type="user_service",
                target_id=existing_usvc.id,
                kinds=(OperationKind.SERVICE_CREATE,),
            )
            if op is not None:
                existing_usvc._operation_id = op.id
            response.headers["Location"] = (
                f"/api/v1/user/services/{existing_usvc.id}"
            )
            return Order.from_model(existing_usvc)

    service = await svc_mngr.get_active_for_order(body.service_id)
    resolved = resolve_service_order(
        service,
        custom_amount=body.custom_amount,
        tier_code=body.tier_code,
        components=body.components,
        form=body.form,
    )
    discount = Decimal("0")
    promo = None
    if body.promocode:
        assert_promotions_allowed(service)
        promo = await promo_mngr.load_valid(
            body.promocode,
            acc,
            service_id=service.id,
        )
        catalog = await promo_mngr.catalog_of(promo)
        if catalog.kind != PromoKind.DISCOUNT:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "promo code is not a discount code",
            )
        discount = promo_mngr.discount_for(catalog, service, base_price=resolved.price)
    usvc = await usvc_mngr.create(
        acc,
        service,
        discount=discount,
        custom_amount=body.custom_amount,
        tier_code=body.tier_code,
        components=body.components,
        form=body.form,
        deliver=False,
    )
    if promo is not None:
        usvc.private_data = {
            **(usvc.private_data or {}),
            "promocode_id": promo.id,
        }
        await promo_mngr.reserve(
            promo,
            acc,
            usvc.id,
            ttl_sec=request.app.state.settings.PROMO_RESERVATION_TTL_SEC,
        )
    op, created = await create_operation(
        usvc_mngr.s,
        account_id=acc.id,
        actor_id=acc.id,
        kind=OperationKind.SERVICE_CREATE,
        target_type="user_service",
        target_id=usvc.id,
        request_payload={"service_id": service.id, "via": "balance"},
        idempotency_key=idem_key,
        request_hash=request_hash,
    )
    if created:
        await schedule_delivery(
            usvc_mngr.s,
            usvc.id,
            utc_now(),
            payload={"via": "balance", "operation_id": op.id},
            rearm=False,
        )
    if idem_row is not None:
        idem_row.response_order_id = usvc.id
    await enqueue_trigger_event(
        usvc_mngr.s,
        TriggerEvent.ORDER_CREATED,
        {
            "order": {"id": usvc.id, "service_id": service.id, "via": "balance"},
            "user": {"id": acc.id, "login": acc.login},
        },
        event_id=f"order:{usvc.id}:created",
    )
    await usvc_mngr.s.commit()
    usvc._operation_id = op.id

    response.headers["Location"] = f"/api/v1/user/services/{usvc.id}"
    await publish_operation_updated(request.app.state.valkey, op)
    await publish_account_event(
        request.app.state.valkey,
        acc.id,
        "order.created",
        {
            "order_id": usvc.id,
            "service_id": service.id,
            "status": usvc.status,
            "price": str(usvc.price),
            "operation_id": op.id,
        },
    )
    return Order.from_model(usvc)


_CUSTOM_ACTION_RE = re.compile(r"^custom\.[a-z][a-z0-9_]{1,31}$")


def _normalize_idem_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    key = raw.strip()
    if not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", key):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Idempotency-Key must be 8-128 chars: letters, digits, . _ : -",
        )
    return key


def _find_custom_action(service: ServiceModel, action_key: str) -> dict | None:
    raw = (service.settings or {}).get("custom_actions")
    if not isinstance(raw, list):
        return None
    for item in raw:
        if isinstance(item, dict) and item.get("key") == action_key:
            return item
    return None


@router.post(
    "/services/{service_id}/action/challenge",
    summary="Request email verification code for custom service action",
    dependencies=[
        Depends(require_perm("user.services.create")),
        Depends(rate_limit("services.action.challenge", LimitKind.SENSITIVE, require_auth=True)),
    ],
)
async def user_service_action_challenge(
    service_id: int,
    body: OrderActionChallengeRequest,
    acc: UserModel = Depends(get_current_acc),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    vk: valkey.Valkey = Depends(get_valkey_client),
    mail: EmailSender = Depends(get_email_sender),
) -> dict:
    usvc = await usvc_mngr.s.scalar(
        select(UserServicesModel).where(
            UserServicesModel.id == service_id,
            UserServicesModel.account_id == acc.id,
        )
    )
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
    service = await svc_mngr.s.get(ServiceModel, usvc.service_id)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog service not found")
    ca_def = _find_custom_action(service, body.action)
    if ca_def is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"custom action '{body.action}' is not allowed")
    verify_mode = ca_def.get("verify", CustomActionVerify.NONE)
    if verify_mode not in (CustomActionVerify.EMAIL, CustomActionVerify.TWOFA_OR_EMAIL):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "email verification is not applicable for this action",
        )
    ttl = await request_email_challenge(vk, mail, acc, usvc.id, body.action)
    return {"sent": True, "ttl": ttl}


@router.post(
    "/services/{service_id}/action",
    response_model=Operation,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Execute action on user service",
    description=(
        "Validates permissions/status/step-up and enqueues async lifecycle action "
        "(stop, start, freeze, unfreeze, delete, custom.<action>). Returns 202 + operation."
    ),
    dependencies=[
        Depends(require_perm("user.services.create")),
        Depends(rate_limit("services.action", LimitKind.SENSITIVE, require_auth=True)),
    ],
)
async def user_service_action(
    service_id: int,
    body: OrderActionRequest,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    acc: UserModel = Depends(get_current_acc),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    vk: valkey.Valkey = Depends(get_valkey_client),
    mail: EmailSender = Depends(get_email_sender),
) -> Operation:
    idem_key = _normalize_idem_key(idempotency_key)
    action_norm = body.action.strip().lower()
    req_hash = (
        hash_operation_request(
            {"service_id": service_id, "action": action_norm}
        )
        if idem_key is not None
        else None
    )
    await lock_account(usvc_mngr.s, acc.id)
    if idem_key is not None:
        existing_op = await find_operation_by_idempotency(
            usvc_mngr.s,
            account_id=acc.id,
            kind=OperationKind.SERVICE_ACTION,
            idempotency_key=idem_key,
        )
        if existing_op is not None:
            if existing_op.request_hash != req_hash:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Idempotency-Key was already used with a different request",
                )
            response.headers["Location"] = (
                f"/api/v1/user/operations/{existing_op.id}"
            )
            return Operation.from_model(existing_op)
    usvc = await usvc_mngr.s.scalar(
        select(UserServicesModel)
        .where(
            UserServicesModel.id == service_id,
            UserServicesModel.account_id == acc.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
    service = await svc_mngr.s.get(ServiceModel, usvc.service_id)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog service not found")
    if usvc.status == UsvcStatus.PROVISIONING:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "service is currently provisioning",
        )
    if service.delivery != Delivery.LUA:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "lifecycle actions are not supported for key services",
        )

    if action_norm == ServiceAction.RENEW:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "action is not allowed; renew requires a new paid order or /renew endpoint",
        )

    if action_norm.startswith("custom."):
        if not _CUSTOM_ACTION_RE.match(action_norm):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"invalid custom action '{action_norm}'")
        ca_def = _find_custom_action(service, action_norm)
        if ca_def is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"action '{action_norm}' is not allowed")
        allowed_statuses = ca_def.get("allowed_statuses") or [UsvcStatus.ACTIVE]
        if usvc.status not in allowed_statuses:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"action '{action_norm}' is not available in status '{usvc.status}'",
            )
        verify_mode = str(ca_def.get("verify") or CustomActionVerify.NONE)
        if verify_mode != CustomActionVerify.NONE:
            cfg = request.app.state.settings
            await verify_step_up(
                vk,
                make_secbox(cfg),
                acc,
                usvc.id,
                action_norm,
                verify_mode,
                body.verify_code,
                email_configured=mail.configured,
            )
    else:
        allowed = {
            ServiceAction.STOP,
            ServiceAction.START,
            ServiceAction.FREEZE,
            ServiceAction.UNFREEZE,
            ServiceAction.DELETE,
        }
        if action_norm not in allowed:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"action '{action_norm}' is not allowed",
            )

    op, created = await create_operation(
        usvc_mngr.s,
        account_id=acc.id,
        actor_id=acc.id,
        kind=OperationKind.SERVICE_ACTION,
        target_type="user_service",
        target_id=usvc.id,
        request_payload={
            "action": action_norm,
            "service_id": service.id,
            "via": "user",
        },
        idempotency_key=idem_key,
        request_hash=req_hash,
    )
    if created:
        await enqueue_operation_task(
            usvc_mngr.s, op, payload={"user_svc_id": usvc.id}
        )
    await usvc_mngr.s.commit()
    response.headers["Location"] = f"/api/v1/user/operations/{op.id}"
    await publish_operation_updated(request.app.state.valkey, op)
    return Operation.from_model(op)


@router.post(
    "/services/{service_id}/renew",
    response_model=Operation,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Renew existing user service from balance",
    description=(
        "Charges balance under account lock, then enqueues async renewal (Lua runs "
        "in worker). Returns 202 + operation."
    ),
    dependencies=[
        Depends(require_perm("user.services.create")),
        Depends(rate_limit("services.renew", LimitKind.SENSITIVE, require_auth=True)),
    ],
)
async def renew_user_service(
    service_id: int,
    body: OrderRenewRequest,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    acc: UserModel = Depends(get_current_acc),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    promo_mngr: PromoCodesMngr = Depends(get_promo_mngr),
) -> Operation:
    idem_key = _normalize_idem_key(idempotency_key)
    req_hash = (
        hash_operation_request(
            {
                "service_id": service_id,
                **body.model_dump(mode="json"),
            }
        )
        if idem_key is not None
        else None
    )
    # Строгий порядок блокировок: сначала аккаунт, затем услуга.
    await lock_account(usvc_mngr.s, acc.id)
    if idem_key is not None:
        existing_op = await find_operation_by_idempotency(
            usvc_mngr.s,
            account_id=acc.id,
            kind=OperationKind.SERVICE_RENEW,
            idempotency_key=idem_key,
        )
        if existing_op is not None:
            if existing_op.request_hash != req_hash:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Idempotency-Key was already used with a different request",
                )
            response.headers["Location"] = (
                f"/api/v1/user/operations/{existing_op.id}"
            )
            return Operation.from_model(existing_op)
    usvc = await usvc_mngr.s.scalar(
        select(UserServicesModel)
        .where(
            UserServicesModel.id == service_id,
            UserServicesModel.account_id == acc.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
    service = await svc_mngr.s.get(ServiceModel, usvc.service_id)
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
    promo = None
    if body.promocode:
        assert_promotions_allowed(service)
        promo = await promo_mngr.load_valid(
            body.promocode,
            acc,
            service_id=service.id,
            order_id=usvc.id,
        )
        catalog = await promo_mngr.catalog_of(promo)
        if catalog.kind != PromoKind.DISCOUNT:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "promo code is not a discount code",
            )
        discount = promo_mngr.discount_for(catalog, service, base_price=quote.price)

    target_config = (
        {**quote.resolved.order_config, "settings": quote.resolved.effective_settings}
        if quote.config_changed
        else None
    )
    if target_config is not None and usvc.pending_order_config is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "another configuration change is already scheduled for the next period",
        )

    final_price = apply_discount_with_floor(service, quote.resolved, discount)
    settings = dict(service.settings or {})
    charged_bonus, charged_balance = UserServicesMngr._charge(
        acc,
        final_price,
        allow_bonus=bool(settings.get("allow_promotions", True)),
        full_bonus_only=bool(settings.get("full_bonus_only", False)),
    )
    if promo is not None:
        await promo_mngr.reserve(
            promo,
            acc,
            usvc.id,
            ttl_sec=request.app.state.settings.PROMO_RESERVATION_TTL_SEC,
        )

    op, created = await create_operation(
        usvc_mngr.s,
        account_id=acc.id,
        actor_id=acc.id,
        kind=OperationKind.SERVICE_RENEW,
        target_type="user_service",
        target_id=usvc.id,
        request_payload={
            "source": "balance",
            "service_id": service.id,
            "duration": quote.duration,
            "price": str(quote.price),
            "final_price": str(final_price),
            "target_config": target_config,
            "config_changed": quote.config_changed,
            "promocode_id": promo.id if promo is not None else None,
            "charged_bonus": str(charged_bonus),
            "charged_balance": str(charged_balance),
            "via": "user",
        },
        idempotency_key=idem_key,
        request_hash=req_hash,
    )
    if created:
        await enqueue_operation_task(
            usvc_mngr.s, op, payload={"user_svc_id": usvc.id}
        )
    await usvc_mngr.s.commit()
    response.headers["Location"] = f"/api/v1/user/operations/{op.id}"
    await publish_operation_updated(request.app.state.valkey, op)
    return Operation.from_model(op)


@router.post(
    "/services/{service_id}/upgrade",
    response_model=Operation,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Instant upgrade of an active user service from balance",
    description=(
        "Charges prorated delta under account lock, then enqueues async upgrade. "
        "Returns 202 + operation."
    ),
    dependencies=[
        Depends(require_perm("user.services.create")),
        Depends(rate_limit("services.upgrade", LimitKind.SENSITIVE, require_auth=True)),
    ],
)
async def upgrade_user_service(
    service_id: int,
    body: OrderUpgradeRequest,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    acc: UserModel = Depends(get_current_acc),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    promo_mngr: PromoCodesMngr = Depends(get_promo_mngr),
) -> Operation:
    idem_key = _normalize_idem_key(idempotency_key)
    req_hash = (
        hash_operation_request(
            {
                "service_id": service_id,
                **body.model_dump(mode="json"),
            }
        )
        if idem_key is not None
        else None
    )
    await lock_account(usvc_mngr.s, acc.id)
    if idem_key is not None:
        existing_op = await find_operation_by_idempotency(
            usvc_mngr.s,
            account_id=acc.id,
            kind=OperationKind.SERVICE_UPGRADE,
            idempotency_key=idem_key,
        )
        if existing_op is not None:
            if existing_op.request_hash != req_hash:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Idempotency-Key was already used with a different request",
                )
            response.headers["Location"] = (
                f"/api/v1/user/operations/{existing_op.id}"
            )
            return Operation.from_model(existing_op)
    usvc = await usvc_mngr.s.scalar(
        select(UserServicesModel)
        .where(
            UserServicesModel.id == service_id,
            UserServicesModel.account_id == acc.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
    service = await svc_mngr.s.get(ServiceModel, usvc.service_id)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog service not found")

    quote = resolve_upgrade_quote(
        usvc,
        service,
        tier_code=body.tier_code,
        components=body.components,
    )
    discount = Decimal("0")
    promo = None
    if body.promocode:
        assert_promotions_allowed(service)
        promo = await promo_mngr.load_valid(
            body.promocode,
            acc,
            service_id=service.id,
            order_id=usvc.id,
        )
        catalog = await promo_mngr.catalog_of(promo)
        if catalog.kind != PromoKind.DISCOUNT:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "promo code is not a discount code")
        discount = promo_mngr.discount_for(catalog, service, base_price=quote.delta_price)

    charge_amt = max(Decimal("0.00"), quote.delta_price - discount)
    settings = dict(service.settings or {})
    charged_bonus, charged_balance = UserServicesMngr._charge(
        acc,
        charge_amt,
        allow_bonus=bool(settings.get("allow_promotions", True)),
        full_bonus_only=bool(settings.get("full_bonus_only", False)),
    )
    if promo is not None:
        await promo_mngr.reserve(
            promo,
            acc,
            usvc.id,
            ttl_sec=request.app.state.settings.PROMO_RESERVATION_TTL_SEC,
        )
    new_cfg = {**quote.resolved.order_config, "settings": quote.resolved.effective_settings}
    op, created = await create_operation(
        usvc_mngr.s,
        account_id=acc.id,
        actor_id=acc.id,
        kind=OperationKind.SERVICE_UPGRADE,
        target_type="user_service",
        target_id=usvc.id,
        request_payload={
            "source": "balance",
            "service_id": service.id,
            "new_config": new_cfg,
            "new_price": str(quote.new_price),
            "old_config": dict(usvc.order_config or {}),
            "old_price": str(usvc.price),
            "promocode_id": promo.id if promo is not None else None,
            "charged_bonus": str(charged_bonus),
            "charged_balance": str(charged_balance),
            "via": "user",
        },
        idempotency_key=idem_key,
        request_hash=req_hash,
    )
    if created:
        await enqueue_operation_task(
            usvc_mngr.s, op, payload={"user_svc_id": usvc.id}
        )
    await usvc_mngr.s.commit()
    response.headers["Location"] = f"/api/v1/user/operations/{op.id}"
    await publish_operation_updated(request.app.state.valkey, op)
    return Operation.from_model(op)


@router.patch(
    "/services/{service_id}/auto-renew",
    response_model=Order,
    summary="Enable or disable auto-renewal from balance",
    dependencies=[
        Depends(require_perm("user.services.create")),
        Depends(rate_limit("services.autorenew", LimitKind.SENSITIVE, require_auth=True)),
    ],
)
async def toggle_user_service_auto_renew(
    service_id: int,
    body: OrderAutoRenewRequest,
    acc: UserModel = Depends(get_current_acc),
    usvc_mngr: UserServicesMngr = Depends(get_usersvc_mngr),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
) -> Order:
    usvc = await usvc_mngr.s.scalar(
        select(UserServicesModel)
        .where(
            UserServicesModel.id == service_id,
            UserServicesModel.account_id == acc.id,
        )
        .with_for_update()
    )
    if usvc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service order not found")
    service = await svc_mngr.s.get(ServiceModel, usvc.service_id)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog service not found")

    if body.enabled:
        settings = dict(service.settings or {})
        if not settings.get("allow_auto_renew", False):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "auto-renewal is not enabled for this service",
            )
        if not settings.get("allow_early_renew", False):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "auto-renewal requires early renewal to be enabled for this service",
            )
        if usvc.status not in (UsvcStatus.ACTIVE, UsvcStatus.STOPPED, UsvcStatus.FROZEN):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"auto-renewal cannot be enabled in status '{usvc.status}'",
            )
        usvc.auto_renew = True
        usvc.auto_renew_attempts = 0
        usvc.auto_renew_last_error = None
        await usvc_mngr.schedule_auto_renew_if_enabled(usvc, service)
    else:
        usvc.auto_renew = False
        await cancel_auto_renew(usvc_mngr.s, usvc.id)

    await usvc_mngr.s.commit()
    return Order.from_model(usvc)


__all__ = ["router"]
