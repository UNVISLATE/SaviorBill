"""Схемы цифровых ключей услуг (запросы/ответы)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ServiceKeyOut(BaseModel):
    """Service key (masked)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    service_id: int
    pool_key: str = Field(
        default="",
        description="Stable key pool: empty for fixed, tier.code for tiered",
    )
    is_used: bool
    used_at: datetime | None = None
    order_id: int | None = None
    created_at: datetime
    value: str = Field(
        default="***",
        description="Always masked; use /reveal",
    )

    @classmethod
    def from_model(cls, m) -> "ServiceKeyOut":  # noqa: ANN001 - ServiceKeysModel
        return cls(
            id=m.id,
            service_id=m.service_id,
            pool_key=str(getattr(m, "pool_key", "") or ""),
            is_used=m.is_used,
            used_at=m.used_at,
            order_id=m.order_id,
            created_at=m.created_at,
            value="***",
        )


class ServiceKeyGlobalOut(ServiceKeyOut):
    """Service key with linked service info for global table."""

    service_name: str | None = None
    service_slug: str | None = None


class ServiceKeyRevealOut(BaseModel):
    """Revealed service key."""

    id: int
    value: str


class _KeyPoolSelectionIn(BaseModel):
    pool_key: str | None = Field(
        default=None,
        max_length=64,
        description="Target key pool; for tiered services equals tier_code",
    )
    tier_code: str | None = Field(
        default=None,
        max_length=64,
        description="Alias of pool_key for tiered key services",
    )

    @model_validator(mode="after")
    def _check_pool_alias(self):
        if self.pool_key and self.tier_code and self.pool_key != self.tier_code:
            raise ValueError("pool_key and tier_code must match")
        return self


class ServiceKeysImportIn(_KeyPoolSelectionIn):
    """Bulk import service keys."""

    values: list[str] = Field(
        min_length=1,
        max_length=5000,
        description="Ready list of key values",
    )


class GlobalServiceKeysImportIn(ServiceKeysImportIn):
    """Bulk import service keys with target service ID."""

    service_id: int = Field(description="Target service ID")


class ServiceKeysImportOut(BaseModel):
    """Bulk import result."""

    added: int
    skipped: int = Field(description="Skipped duplicates in request")
    keys: list[ServiceKeyOut]


class ServiceStockPoolOut(BaseModel):
    """Key stock for a single pool (default pool or one tariff)."""

    pool_key: str = Field(default="", description="Pool key ('' for fixed)")
    tier_code: str | None = Field(default=None, description="Tariff code for tiered")
    tier_title: str | None = Field(default=None, description="Tariff title")
    available: int
    used: int = 0
    total: int = 0
    out_of_stock: bool = False
    stock_status: str = Field(
        default="ok", description="'ok' | 'low' | 'out_of_stock'"
    )

    @classmethod
    def build(
        cls,
        *,
        pool_key: str,
        available: int,
        threshold: int,
        used: int = 0,
        total: int | None = None,
        tier_code: str | None = None,
        tier_title: str | None = None,
    ) -> "ServiceStockPoolOut":
        if available <= 0:
            status_str = "out_of_stock"
        elif available < threshold:
            status_str = "low"
        else:
            status_str = "ok"
        return cls(
            pool_key=pool_key,
            tier_code=tier_code,
            tier_title=tier_title,
            available=available,
            used=used,
            total=total if total is not None else available + used,
            out_of_stock=available == 0,
            stock_status=status_str,
        )


class ServiceStockOut(BaseModel):
    """Service key stock (selected pool/aggregate plus per-pool breakdown)."""

    service_id: int
    available: int
    out_of_stock: bool = Field(description="available == 0")
    price_type: str = "fixed"
    pool_key: str = ""
    stock_status: str = "ok"
    threshold: int = 5
    pools: list[ServiceStockPoolOut] = Field(default_factory=list)

    @classmethod
    def build(
        cls,
        service_id: int,
        available: int,
        *,
        threshold: int = 5,
        pools: list[ServiceStockPoolOut] | None = None,
        pool_key: str = "",
        price_type: str = "fixed",
    ) -> "ServiceStockOut":
        if available <= 0:
            status_str = "out_of_stock"
        elif available < threshold:
            status_str = "low"
        else:
            status_str = "ok"
        return cls(
            service_id=service_id,
            available=available,
            out_of_stock=available == 0,
            price_type=price_type,
            pool_key=pool_key,
            stock_status=status_str,
            threshold=threshold,
            pools=pools or [],
        )


class ServiceStockItem(BaseModel):
    """Stock overview for a single service (aggregated + per-pool)."""

    service_id: int
    service_name: str
    service_slug: str
    catalog_id: int | None = None
    catalog_name: str | None = None
    price: Decimal
    currency: str
    price_type: str = "fixed"
    is_active: bool
    available_keys: int
    used_keys: int
    total_keys: int
    stock_status: str = Field(description="'ok' | 'low' | 'out_of_stock'")
    pools: list[ServiceStockPoolOut] = Field(default_factory=list)


class ServiceKeysOverviewOut(BaseModel):
    """Overall summary of keys pool and per-service status."""

    total_available: int
    total_used: int
    total_keys: int
    out_of_stock_count: int
    low_stock_count: int
    threshold: int = Field(default=5, description="Low keys threshold")
    items: list[ServiceStockItem]


__all__ = [
    "GlobalServiceKeysImportIn",
    "ServiceKeyGlobalOut",
    "ServiceKeyOut",
    "ServiceKeyRevealOut",
    "ServiceKeysImportIn",
    "ServiceKeysImportOut",
    "ServiceKeysOverviewOut",
    "ServiceStockItem",
    "ServiceStockOut",
    "ServiceStockPoolOut",
]
