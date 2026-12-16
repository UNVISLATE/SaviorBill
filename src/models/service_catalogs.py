"""Иерархический каталог услуг (ServiceCatalogsModel) + менеджер (ServiceCatalogsMngr)."""

from __future__ import annotations

from datetime import datetime

from fastapi import HTTPException, status
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from models import Base
from utils.datetime_utils import utc_now


class ServiceCatalogsModel(Base):
    """Каталог (или подкаталог) услуг."""

    __tablename__ = "svc_catalogs"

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

    name: Mapped[str] = mapped_column(String(128), nullable=False)
    slug: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False
    )
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("svc_catalogs.id", ondelete="CASCADE"), nullable=True, index=True
    )
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    icon: Mapped[str | None] = mapped_column(String(512), nullable=True)
    sort: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class StorefrontSlugModel(Base):
    """Global slug registry shared by catalogs and services."""

    __tablename__ = "storefront_slugs"
    __table_args__ = (
        UniqueConstraint(
            "entity_type", "entity_id", name="uq_storefront_slugs_entity"
        ),
        CheckConstraint(
            "entity_type IN ('catalog', 'service')",
            name="ck_storefront_slugs_entity_type",
        ),
    )

    slug: Mapped[str] = mapped_column(String(64), primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(16), nullable=False)
    entity_id: Mapped[int] = mapped_column(Integer, nullable=False)


class ServiceCatalogsMngr:
    """CRUD иерархических каталогов услуг."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def list_all(self) -> list[ServiceCatalogsModel]:
        rows = await self.s.scalars(
            select(ServiceCatalogsModel).order_by(
                ServiceCatalogsModel.sort, ServiceCatalogsModel.id
            )
        )
        return list(rows)

    async def by_id(self, catalog_id: int) -> ServiceCatalogsModel | None:
        return await self.s.get(ServiceCatalogsModel, catalog_id)

    async def _ensure_slug_available(
        self, slug: str, *, exclude_catalog_id: int | None = None
    ) -> None:
        from models.service import ServiceModel

        catalog_id = await self.s.scalar(
            select(ServiceCatalogsModel.id).where(ServiceCatalogsModel.slug == slug)
        )
        if catalog_id is not None and catalog_id != exclude_catalog_id:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "slug already taken by catalog"
            )
        service_id = await self.s.scalar(
            select(ServiceModel.id).where(ServiceModel.slug == slug)
        )
        if service_id is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "slug already taken by service"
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

    async def create(self, data: dict) -> ServiceCatalogsModel:
        await self._ensure_slug_available(data["slug"])
        parent_id = data.get("parent_id")
        if parent_id is not None and await self.by_id(parent_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "parent catalog not found")
        cat = ServiceCatalogsModel(**data)
        self.s.add(cat)
        await self._flush_slug_guard()
        return cat

    async def update(self, catalog_id: int, data: dict) -> ServiceCatalogsModel:
        cat = await self.by_id(catalog_id)
        if cat is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog not found")
        if data.get("parent_id") == catalog_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "catalog cannot be its own parent"
            )
        new_slug = data.get("slug")
        if new_slug is not None and new_slug != cat.slug:
            await self._ensure_slug_available(new_slug, exclude_catalog_id=cat.id)
        for field, value in data.items():
            setattr(cat, field, value)
        await self._flush_slug_guard()
        return cat

    async def delete(self, catalog_id: int) -> None:
        cat = await self.by_id(catalog_id)
        if cat is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "catalog not found")
        await self.s.delete(cat)
        await self.s.flush()


__all__ = [
    "ServiceCatalogsModel",
    "ServiceCatalogsMngr",
    "StorefrontSlugModel",
]
