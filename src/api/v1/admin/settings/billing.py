"""Админ: политики биллинга (возвраты, retry, ключи)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from dependencies.rbac import require_perm
from dependencies.settings import SystemSettingsMngr, get_settings_mngr
from services.audit import audit

router = APIRouter()

Policy = Literal["balance", "review", "refund"]
FallbackPolicy = Literal["balance", "review"]


class BillingPolicy(BaseModel):
    missing_service_policy: Policy = "balance"
    refund_fallback: FallbackPolicy = "balance"
    delivery_failure_policy: Policy = "balance"
    delivery_max_attempts: int = Field(default=3, ge=1, le=20)
    delivery_retry_backoff_sec: int = Field(default=60, ge=0, le=86400)
    key_reservation_mode: Literal["none", "ttl"] = "none"
    key_reservation_ttl_sec: int = Field(default=1800, ge=60, le=604800)
    key_shortage_policy: Policy = "balance"


async def _read(settings: SystemSettingsMngr) -> BillingPolicy:
    return BillingPolicy(
        missing_service_policy=await settings.get(
            "billing.settlement.missing_service_policy", "balance"
        ),
        refund_fallback=await settings.get(
            "billing.settlement.refund_fallback", "balance"
        ),
        delivery_failure_policy=await settings.get(
            "orders.delivery.failure_policy", "balance"
        ),
        delivery_max_attempts=await settings.get_int(
            "orders.delivery.max_attempts", 3
        ),
        delivery_retry_backoff_sec=await settings.get_int(
            "orders.delivery.retry_backoff_sec", 60
        ),
        key_reservation_mode=await settings.get("keys.reservation.mode", "none"),
        key_reservation_ttl_sec=await settings.get_int(
            "keys.reservation.ttl_sec", 1800
        ),
        key_shortage_policy=await settings.get("keys.shortage.policy", "balance"),
    )


@router.get(
    "",
    response_model=BillingPolicy,
    dependencies=[Depends(require_perm("settings.billing.read"))],
    summary="Billing policy settings",
)
async def get_billing_policy(
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> BillingPolicy:
    return await _read(settings)


@router.put(
    "",
    response_model=BillingPolicy,
    dependencies=[Depends(require_perm("settings.billing.edit"))],
    summary="Update billing policy settings",
)
async def update_billing_policy(
    body: BillingPolicy,
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> BillingPolicy:
    values = {
        "billing.settlement.missing_service_policy": body.missing_service_policy,
        "billing.settlement.refund_fallback": body.refund_fallback,
        "orders.delivery.failure_policy": body.delivery_failure_policy,
        "orders.delivery.max_attempts": str(body.delivery_max_attempts),
        "orders.delivery.retry_backoff_sec": str(body.delivery_retry_backoff_sec),
        "keys.reservation.mode": body.key_reservation_mode,
        "keys.reservation.ttl_sec": str(body.key_reservation_ttl_sec),
        "keys.shortage.policy": body.key_shortage_policy,
    }
    for key, value in values.items():
        await settings.set(key, value)
    await audit(
        settings.s,
        action="settings.billing.update",
        target_type="settings",
        target_id="billing",
        meta={"keys": sorted(values)},
    )
    await settings.s.commit()
    return await _read(settings)


__all__ = ["router", "BillingPolicy"]
