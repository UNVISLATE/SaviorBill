"""Эталонная услуга каталога (ServiceModel) + менеджер (ServiceMngr)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import (
    Index,
    func,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    Numeric,
    Select,
    String,
    Text,
    select,
)
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, noload, relationship

from models import Base
from enums import Delivery, PriceType, UsvcStatus
from models.service_catalogs import ServiceCatalogsModel
from models.system_scripts import SystemScriptsModel
from utils.datetime_utils import utc_now

# Статусы выданных услуг, которые считаются "активными" (не завершёнными) —
# для мягкого предупреждения при деактивации услуги с такими заказами.
_ACTIVE_USVC_STATUSES = (
    UsvcStatus.PENDING,
    UsvcStatus.PROVISIONING,
    UsvcStatus.ACTIVE,
    UsvcStatus.FROZEN,
)


class ServiceModel(Base):
    """Услуга-объект каталога (эталон)."""

    __tablename__ = "services"
    __table_args__ = (
        Index("ix_trgm_services_name", "name", postgresql_using="gin", postgresql_ops={"name": "gin_trgm_ops"}),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        server_default=func.now(),
        nullable=False,
    )

    slug: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Каталог (NULL — корневой товар, см. ServiceCatalogsModel).
    catalog_id: Mapped[int | None] = mapped_column(
        ForeignKey("svc_catalogs.id", ondelete="SET NULL"), nullable=True, index=True
    )

    price: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0"), server_default="0", nullable=False
    )
    currency: Mapped[str] = mapped_column(String(8), default="RUB", nullable=False)

    # Тип ценообразования: fixed | custom | tiered | configurable (см. PriceType).
    price_type: Mapped[str] = mapped_column(
        String(16), default=PriceType.FIXED, server_default=PriceType.FIXED, nullable=False
    )
    # Конфигурация ценообразования (min/max/step/form для custom, tiers для tiered, components для configurable).
    pricing_config: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )

    # key | lua (см. Delivery).
    delivery: Mapped[str] = mapped_column(
        String(8), default=Delivery.KEY, nullable=False
    )
    lua_script_id: Mapped[int | None] = mapped_column(
        ForeignKey("lua_scripts.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    # Версия скрипта: NULL — latest (по умолчанию), число — закреплённая версия.
    # Если pinned-версия удалена, выполнение должно завершиться ошибкой, а не
    # перейти на latest — это проверяется в resolve_version().
    lua_script_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Кастом-параметры услуги (снимок прокидывается в скрипт как ctx.params).
    params: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )
    # JSON-настройки эталонной услуги (ctx.service.settings).
    settings: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )

    # Срок действия услуги в секундах (NULL — бессрочная). Используется фоновым executor'ом
    # для планирования истечения, если lua-шаблон сам не вернул expires_at.
    duration: Mapped[int | None] = mapped_column(Integer, nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Расширяемые JSONB-атрибуты плагинов (Core Plugins Engine)
    custom_public: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )
    custom_private: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )

    # Вложения товара (фото/видео), см. ServiceAttachmentModel.
    attachments: Mapped[list["ServiceAttachmentModel"]] = relationship(  # noqa: F821
        "ServiceAttachmentModel",
        order_by="ServiceAttachmentModel.position, ServiceAttachmentModel.id",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


def _resolve_min_price(price_type: str, pricing_cfg: dict | None) -> Decimal | None:
    """Zero-Trust: автовычисление минимальной базовой цены для каталога."""
    if not isinstance(pricing_cfg, dict):
        return None
    if price_type == PriceType.CUSTOM:
        min_v = pricing_cfg.get("min")
        if min_v is not None:
            try:
                return Decimal(str(min_v))
            except Exception:
                pass
    elif price_type == PriceType.TIERED:
        tiers = pricing_cfg.get("tiers", [])
        prices: list[Decimal] = []
        if isinstance(tiers, list):
            for t in tiers:
                if isinstance(t, dict):
                    if "price" in t:
                        try:
                            p = Decimal(str(t["price"]))
                            if p > 0:
                                prices.append(p)
                        except Exception:
                            pass
                    if isinstance(t.get("subtiers"), list):
                        for st in t["subtiers"]:
                            if isinstance(st, dict) and "price" in st:
                                try:
                                    p = Decimal(str(st["price"]))
                                    if p > 0:
                                        prices.append(p)
                                except Exception:
                                    pass
        if prices:
            return min(prices)
    return None


class ServiceMngr:
    """Доступ к каталогу услуг и их администрирование."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def list_active(self, catalog_id: int | None = None) -> list[ServiceModel]:
        rows = await self.s.scalars(self.stmt_active(catalog_id))
        return list(rows)

    def stmt_active(self, catalog_id: int | None = None) -> Select:
        """Базовый select активных услуг (для пагинации).

        :arg catalog_id: опциональный фильтр по каталогу.
        :return: select без limit/offset, упорядоченный по id.
        """
        stmt = select(ServiceModel).where(ServiceModel.is_active.is_(True))
        if catalog_id is not None:
            stmt = stmt.where(ServiceModel.catalog_id == catalog_id)
        return stmt.order_by(ServiceModel.id)

    def stmt_all(self) -> Select:
        """Базовый select всех услуг (для пагинации)."""
        return select(ServiceModel).order_by(ServiceModel.id)

    async def by_id(self, service_id: int) -> ServiceModel | None:
        return await self.s.get(ServiceModel, service_id)

    async def get_active(self, service_id: int) -> ServiceModel:
        svc = await self.by_id(service_id)
        if svc is None or not svc.is_active:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service not found")
        if svc.delivery == Delivery.LUA and svc.lua_script_id:
            script = await self.s.get(SystemScriptsModel, svc.lua_script_id)
            if script is None or not script.is_active:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "service fulfillment script is not available",
                )
        return svc

    async def get_active_by_slug(self, slug: str) -> ServiceModel:
        service_id = await self.s.scalar(
            select(ServiceModel.id).where(
                ServiceModel.slug == slug,
                ServiceModel.is_active.is_(True),
            )
        )
        if service_id is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service not found")
        return await self.get_active(int(service_id))

    async def get_active_for_order(self, service_id: int) -> ServiceModel:
        """Лёгкая выборка услуги для заказа: без attachments и с проверкой скрипта одним запросом."""
        stmt = (
            select(ServiceModel)
            .options(noload(ServiceModel.attachments))
            .outerjoin(
                SystemScriptsModel,
                SystemScriptsModel.id == ServiceModel.lua_script_id,
            )
            .where(
                ServiceModel.id == service_id,
                ServiceModel.is_active.is_(True),
            )
            .add_columns(SystemScriptsModel.is_active)
        )
        row = (await self.s.execute(stmt)).first()
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service not found")
        svc = row[0]
        script_active = row[1]
        if svc.delivery == Delivery.LUA and svc.lua_script_id:
            if script_active is not True:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "service fulfillment script is not available",
                )
        return svc

    async def _validate_catalog(self, catalog_id: int | None) -> None:
        """404, если указанный каталог не существует."""
        if catalog_id is None:
            return
        if await self.s.get(ServiceCatalogsModel, catalog_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog not found")

    async def _validate_lua_script(
        self, delivery: str | None, lua_script_id: int | None
    ) -> None:
        """400, если для lua-доставки скрипт не задан/не найден/неактивен."""
        if delivery != Delivery.LUA:
            return
        if lua_script_id is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "lua_script_id is required for delivery=lua",
            )
        script = await self.s.get(SystemScriptsModel, lua_script_id)
        if script is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "lua_script_id: script not found"
            )
        if not script.is_active:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "lua_script_id: script is inactive"
            )

    async def _active_orders_warning(self, service_id: int) -> list[str]:
        """Мягкое предупреждение: у услуги есть незавершённые выдачи.

        Не блокирует деактивацию (soft-warning, не 409) — по решению
        пользователя это некритичная ситуация.
        """
        from models.user_services import UserServicesModel  # разрыв цикла импорта

        count = await self.s.scalar(
            select(func.count())
            .select_from(UserServicesModel)
            .where(
                UserServicesModel.service_id == service_id,
                UserServicesModel.status.in_(_ACTIVE_USVC_STATUSES),
            )
        )
        if count:
            return [
                f"у услуги есть {count} незавершённых выдач(и) — "
                "они продолжат обслуживаться штатно, но новые заказы больше не создать"
            ]
        return []

    async def _snapshot_manifest(
        self,
        delivery: str,
        lua_script_id: int | None,
        settings: dict,
        *,
        replace: bool = False,
    ) -> dict:
        """Зафиксировать манифест Lua-скрипта в настройках услуги.

        Манифест — часть контракта скрипта, но услуга должна оставаться
        самодостаточной: при откате/удалении скрипта форма заказа не должна
        внезапно исчезнуть. Поэтому на сохранении услуги храним снимок.
        """
        if delivery != Delivery.LUA or not lua_script_id:
            return settings
        script = await self.s.get(SystemScriptsModel, lua_script_id)
        manifest = (script.settings or {}).get("manifest") if script else None
        if isinstance(manifest, dict) and (replace or "manifest" not in settings):
            return {**settings, "manifest": manifest}
        if replace:
            settings = dict(settings)
            settings.pop("manifest", None)
        return settings

    async def _ensure_slug_available(
        self, slug: str, *, exclude_service_id: int | None = None
    ) -> None:
        service_id = await self.s.scalar(
            select(ServiceModel.id).where(ServiceModel.slug == slug)
        )
        if service_id is not None and service_id != exclude_service_id:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "slug already taken by service"
            )
        catalog_id = await self.s.scalar(
            select(ServiceCatalogsModel.id).where(ServiceCatalogsModel.slug == slug)
        )
        if catalog_id is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "slug already taken by catalog"
            )

    async def _flush_slug_guard(self) -> None:
        try:
            await self.s.flush()
        except IntegrityError as exc:
            await self.s.rollback()
            if "storefront_slugs" in str(exc.orig):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "slug already taken by catalog or service",
                ) from exc
            raise

    async def create(self, data: dict) -> ServiceModel:
        await self._ensure_slug_available(data["slug"])
        await self._validate_catalog(data.get("catalog_id"))
        delivery = data.get("delivery", Delivery.KEY)
        lua_script_id = data.get("lua_script_id")
        await self._validate_lua_script(delivery, lua_script_id)
        if "pricing_config" in data and isinstance(data["pricing_config"], dict):
            # Манифест не хранится в pricing_config услуги — источник истины
            # скрипт, а в settings услуги лежит снимок для runtime.
            data["pricing_config"].pop("manifest", None)
        data["settings"] = await self._snapshot_manifest(
            delivery, lua_script_id, data.get("settings") or {}
        )
        # Бэк автоматически подставляет минимальную цену для динамических режимов
        price_type = data.get("price_type", PriceType.FIXED)
        if price_type in (PriceType.CUSTOM, PriceType.TIERED):
            pricing_cfg = data.get("pricing_config")
            auto_p = _resolve_min_price(price_type, pricing_cfg)
            if auto_p is not None:
                data["price"] = auto_p

        svc = ServiceModel(**data)
        self.s.add(svc)
        await self._flush_slug_guard()
        return svc

    async def update(
        self, service_id: int, data: dict
    ) -> tuple[ServiceModel, list[str]]:
        svc = await self.by_id(service_id)
        if svc is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "service not found")
        if "catalog_id" in data:
            await self._validate_catalog(data["catalog_id"])
        new_slug = data.get("slug")
        if new_slug is not None and new_slug != svc.slug:
            await self._ensure_slug_available(new_slug, exclude_service_id=svc.id)
        if "delivery" in data or "lua_script_id" in data:
            delivery = data.get("delivery", svc.delivery)
            lua_script_id = data.get("lua_script_id", svc.lua_script_id)
            await self._validate_lua_script(delivery, lua_script_id)
        target_price_type = data.get("price_type", svc.price_type)
        target_delivery = data.get("delivery", svc.delivery)
        if target_delivery == "key" and target_price_type not in (
            PriceType.FIXED,
            PriceType.TIERED,
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "delivery 'key' is only supported for price_type 'fixed' or 'tiered'",
            )
        if "pricing_config" in data and data["pricing_config"] is not None:
            if isinstance(data["pricing_config"], dict):
                data["pricing_config"].pop("manifest", None)
            from schemas.service import validate_pricing_config
            data["pricing_config"] = validate_pricing_config(
                target_price_type, data["pricing_config"]
            )
        if "settings" in data or "delivery" in data or "lua_script_id" in data:
            script_changed = (
                ("delivery" in data and data["delivery"] != svc.delivery)
                or (
                    "lua_script_id" in data
                    and data["lua_script_id"] != svc.lua_script_id
                )
                or (
                    "lua_script_version" in data
                    and data["lua_script_version"] != svc.lua_script_version
                )
            )
            settings = dict(data.get("settings") or svc.settings or {})
            if script_changed:
                settings.pop("manifest", None)
            data["settings"] = await self._snapshot_manifest(
                data.get("delivery", svc.delivery),
                data.get("lua_script_id", svc.lua_script_id),
                settings,
                replace=script_changed,
            )

        warnings: list[str] = []
        if data.get("is_active") is False and svc.is_active:
            warnings = await self._active_orders_warning(service_id)

        # Бэк автоматически подставляет минимальную цену для динамических режимов
        price_type = data.get("price_type", svc.price_type)
        if price_type in (PriceType.CUSTOM, PriceType.TIERED):
            pricing_cfg = data.get("pricing_config", svc.pricing_config)
            auto_p = _resolve_min_price(price_type, pricing_cfg)
            if auto_p is not None:
                data["price"] = auto_p

        for field, value in data.items():
            setattr(svc, field, value)
        await self._flush_slug_guard()
        return svc, warnings


__all__ = ["ServiceModel", "ServiceMngr"]
