"""Выдача услуги цифровым ключом из пула (``service_keys``)."""

from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy import case, or_, select

from lifecycle.delivery.base import BaseIssuer
from utils.datetime_utils import utc_now


class KeyService(BaseIssuer):
    """Берёт первый свободный ключ услуги и помечает его использованным."""

    async def run_action(self, usvc, service, acc, action: str) -> None:  # noqa: ANN001
        if action == "renew":
            raise HTTPException(
                status.HTTP_402_PAYMENT_REQUIRED,
                "renewal requires a new paid order",
            )
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "lifecycle actions are not supported for key services",
        )

    async def issue(self, usvc, service, acc) -> None:  # noqa: ANN001 — ORM-объекты
        from models.service_keys import ServiceKeysModel, key_pool_for_order

        pool_key = key_pool_for_order(service, getattr(usvc, "order_config", None))
        now = utc_now()
        key = await self.s.scalar(
            select(ServiceKeysModel)
            .where(
                ServiceKeysModel.service_id == service.id,
                ServiceKeysModel.pool_key == pool_key,
                ServiceKeysModel.is_used.is_(False),
                or_(
                    ServiceKeysModel.reserved_order_id == usvc.id,
                    ServiceKeysModel.reserved_order_id.is_(None),
                    ServiceKeysModel.reserved_until.is_(None),
                    ServiceKeysModel.reserved_until < now,
                ),
            )
            .order_by(
                case(
                    (ServiceKeysModel.reserved_order_id == usvc.id, 0),
                    else_=1,
                ),
                ServiceKeysModel.id,
            )
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if key is None:
            raise RuntimeError("нет доступных ключей для услуги")

        key.is_used = True
        key.order_id = usvc.id
        key.reserved_order_id = None
        key.reserved_until = None
        key.used_at = utc_now()
        value = self.box.open(key.value) if self.box is not None else key.value
        usvc.public_data = {"key": value}
        usvc.private_data = {**(usvc.private_data or {}), "digikey_id": key.id}

        if getattr(self.bus, "vk", None) is not None:
            from services.key_stock import schedule_stock_invalidation

            schedule_stock_invalidation(self.s, self.bus.vk, service.id, pool_key)

        if self.dispatcher is not None:
            from lifecycle.triggers.stock import check_and_fire_key_stock_triggers

            await check_and_fire_key_stock_triggers(
                self.s, service, self.dispatcher, pool_key=pool_key
            )


__all__ = ["KeyService"]
