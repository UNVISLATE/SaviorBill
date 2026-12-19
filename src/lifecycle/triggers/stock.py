"""Триггеры остатков цифровых ключей по пулам (услуга/тариф)."""

from __future__ import annotations

import logging
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lifecycle.triggers.events import TriggerEvent

log = logging.getLogger("saviorbill.triggers.stock")


async def check_and_fire_key_stock_triggers(
    session: AsyncSession,
    service,  # noqa: ANN001 - ServiceModel
    dispatcher,  # noqa: ANN001 - TriggerDispatcher | None
    *,
    pool_key: str | None = None,
) -> None:
    """Проверить остаток ключей по пулу и отправить события триггеров.

    Для fixed-услуги пул один (``""``), для tiered проверяются все тарифы
    (или только переданный ``pool_key``). Контекст содержит ``pool_key`` и
    ``tier_code`` (``None`` для fixed).
    """
    if dispatcher is None or service is None:
        return

    from models.service_keys import (
        DEFAULT_POOL_KEY,
        ServiceKeysMngr,
        ServiceKeysModel,
        tier_codes_for_service,
    )

    try:
        threshold = 5
        if getattr(dispatcher, "settings", None) is not None:
            threshold = await dispatcher.settings.get_int("service.keys_low_threshold", 5) or 5
        else:
            from models.system_settings import SystemSettingsModel

            row = await session.get(SystemSettingsModel, "service.keys_low_threshold")
            if row is not None and row.value is not None:
                try:
                    threshold = int(row.value)
                except ValueError:
                    threshold = 5

        if tier_codes_for_service(service):
            pools = [pool_key] if pool_key is not None else tier_codes_for_service(service)
        else:
            pools = [DEFAULT_POOL_KEY]

        for pool in pools:
            remaining = await session.scalar(
                select(func.count(ServiceKeysModel.id)).where(
                    ServiceKeysModel.service_id == service.id,
                    ServiceKeysModel.pool_key == (pool or DEFAULT_POOL_KEY),
                    ServiceKeysModel.is_used.is_(False),
                    ServiceKeysMngr._available_condition(),
                )
            )
            remaining = int(remaining or 0)

            ctx = {
                "service_id": service.id,
                "service_name": service.name,
                "service_slug": service.slug,
                "keys_left": remaining,
                "threshold": threshold,
                "pool_key": pool or DEFAULT_POOL_KEY,
                "tier_code": (pool or DEFAULT_POOL_KEY) or None,
            }

            if remaining == 0:
                await dispatcher.fire(TriggerEvent.SERVICE_KEYS_EMPTY, ctx)
            elif remaining < threshold:
                await dispatcher.fire(TriggerEvent.SERVICE_KEYS_LOW, ctx)
                await dispatcher.fire(TriggerEvent.KEY_STOCK_LOW, ctx)
    except Exception:  # noqa: BLE001
        log.exception(
            "Ошибка при проверке триггеров остатков ключей для услуги id=%s",
            getattr(service, "id", None),
        )


__all__ = ["check_and_fire_key_stock_triggers"]
