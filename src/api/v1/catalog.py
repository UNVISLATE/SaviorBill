from __future__ import annotations

from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import func, select

from dependencies.auth import get_current_acc_optional
from dependencies.catalog import (
    ServiceCatalogsMngr,
    ServiceKeysMngr,
    ServiceMngr,
    get_catalog_mngr,
    get_service_mngr,
    get_servicekeys_mngr,
)
from dependencies.promo import PromoCodesMngr, get_promo_mngr
from dependencies.ratelimit import LimitKind, authenticated_ident, enforce_rate_limit, rate_limit
from dependencies.settings import SystemSettingsMngr, get_settings_reader
from dependencies.valkey import get_valkey_client
import valkey.asyncio as valkey
from enums import Delivery, PriceType
from models.service import ServiceModel
from models.user import UserModel
from models.service_keys import tier_codes_for_service
from schemas.catalog import CatalogResponse
from schemas.page import Page
from schemas.promo import PromoQuote
from schemas.service import Service
from services.catalog_access import require_catalog_access
from services.catalog_cache import (
    get_cached_catalogs,
    get_cached_catalogs_raw,
    get_cached_catalog_ids,
    get_cached_catalog_page,
    get_cached_service_entities,
    get_cached_service_raw,
    set_cached_catalogs,
    set_cached_catalog_ids,
    set_cached_catalog_page,
    set_cached_service_entities,
)
from services.key_stock import (
    load_stock_availability,
    stock_status,
)
from utils.pagination import PageParams, page_params, paginate
from utils.public_pagination import normalize_public_limit

router = APIRouter(prefix="/api/v1/catalog", tags=["catalog"])


_DYNAMIC_STOCK_FIELDS = ("out_of_stock", "stock_status", "stock_status_by_tier")


def _static_service_dump(svc: Service) -> dict[str, Any]:
    """Dump static card fields only: stock is always overlaid on read."""
    data = svc.model_dump(mode="json")
    for field in _DYNAMIC_STOCK_FIELDS:
        data.pop(field, None)
    return data


def _service_pool_refs(svc: Service) -> list[tuple[int, str]]:
    """Пулы, остатки которых нужны для карточки key-услуги."""
    if svc.delivery != Delivery.KEY:
        return []
    if svc.price_type == PriceType.TIERED:
        codes = tier_codes_for_service(svc)
        if codes:
            return [(int(svc.id), code) for code in codes]
    return [(int(svc.id), "")]


def _overlay_service_stock(
    svc: Service,
    availability: dict[tuple[int, str], int],
    threshold: int,
) -> Service:
    if svc.delivery != Delivery.KEY:
        return svc.with_stock_status(None)
    if svc.price_type == PriceType.TIERED:
        codes = tier_codes_for_service(svc)
        if codes:
            by_tier = {
                code: stock_status(availability.get((int(svc.id), code), 0), threshold)
                for code in codes
            }
            values = list(by_tier.values())
            if all(v == "out_of_stock" for v in values):
                aggregate = "out_of_stock"
            elif any(v != "in_stock" for v in values):
                aggregate = "low_stock"
            else:
                aggregate = "in_stock"
            return svc.with_stock_status(aggregate, by_tier)
    status_val = stock_status(
        availability.get((int(svc.id), ""), 0), threshold
    )
    return svc.with_stock_status(status_val)


async def _apply_stock_overlay(
    items: list[Service],
    *,
    session,  # noqa: ANN001 - AsyncSession
    vk: valkey.Valkey,
    settings: SystemSettingsMngr,
    use_cache: bool,
) -> list[Service]:
    refs: list[tuple[int, str]] = []
    for svc in items:
        refs.extend(_service_pool_refs(svc))
    threshold = await settings.get_int("service.keys_low_threshold", 5) or 5
    availability = (
        await load_stock_availability(
            session,
            vk,
            refs,
            settings,
            use_cache=use_cache,
        )
        if refs
        else {}
    )
    return [
        _overlay_service_stock(svc, availability, int(threshold)) for svc in items
    ]


async def _catalog_subtree_ids(mngr: ServiceMngr, root_id: int) -> list[int]:
    """Вернуть ID каталога и всех его вложенных подкаталогов."""
    catalogs = await ServiceCatalogsMngr(mngr.s).list_all()
    children: dict[int | None, list[int]] = {}
    for cat in catalogs:
        children.setdefault(cat.parent_id, []).append(cat.id)
    result: list[int] = []
    seen: set[int] = set()
    stack = [root_id]
    while stack:
        cid = stack.pop()
        if cid in seen:
            continue
        seen.add(cid)
        result.append(cid)
        stack.extend(children.get(cid, []))
    return result


async def _serve_public_service(
    request: Request,
    response: Response,
    *,
    svc_model,
    promo: str | None,
    acc: UserModel | None,
    keys_mngr: ServiceKeysMngr,
    promo_mngr: PromoCodesMngr,
    settings: SystemSettingsMngr,
    vk: valkey.Valkey,
) -> Service:
    service_id = int(svc_model.id)
    cache_enabled_raw = await settings.get("catalog.cache.enabled", "1")
    cache_enabled = cache_enabled_raw.strip().lower() in ("1", "true", "yes", "on")

    ttl_raw = await settings.get("cache.catalog.ttl_sec", "3600")
    ttl = int(ttl_raw) if ttl_raw and ttl_raw.isdigit() else 3600

    if cache_enabled and not promo:
        raw_cached = await get_cached_service_raw(vk, service_id)
        if raw_cached is not None:
            try:
                cached = Service.model_validate_json(raw_cached)
            except Exception:  # noqa: BLE001 - битый кэш пересчитаем из БД
                cached = None
            if cached is not None:
                overlaid = await _apply_stock_overlay(
                    [cached],
                    session=keys_mngr.s,
                    vk=vk,
                    settings=settings,
                    use_cache=True,
                )
                return overlaid[0]

    static_service = Service.from_model(svc_model)
    if cache_enabled:
        await set_cached_service_entities(
            vk, {service_id: _static_service_dump(static_service)}, ttl_sec=ttl
        )
    result = (
        await _apply_stock_overlay(
            [static_service],
            session=keys_mngr.s,
            vk=vk,
            settings=settings,
            use_cache=cache_enabled,
        )
    )[0]

    if promo:
        if acc is None:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "authentication required to preview promo code",
            )
        await enforce_rate_limit(
            request,
            response,
            settings,
            authenticated_ident(acc),
            "catalog.promo_quote",
            LimitKind.SENSITIVE,
        )
        valid, discount, reason = await promo_mngr.quote_for(promo, svc_model, acc)
        result = result.with_promo_quote(
            PromoQuote(
                valid=valid,
                code=promo,
                service_id=service_id,
                price=svc_model.price,
                discount=discount,
                final_price=svc_model.price - discount,
                reason=reason,
            )
        )
    return result


@router.get(
    "/catalogs",
    response_model=list[CatalogResponse],
    summary="Catalog tree",
    dependencies=[Depends(rate_limit("catalog.read", LimitKind.DEFAULT))],
)
async def list_catalogs(
    request: Request,
    acc: UserModel | None = Depends(get_current_acc_optional),
    vk: valkey.Valkey = Depends(get_valkey_client),
    settings: SystemSettingsMngr = Depends(get_settings_reader),
) -> list[CatalogResponse] | Response:
    await require_catalog_access(acc, settings)
    """Все активные каталоги (плоско; иерархия — через parent_id). Кешируется в Valkey."""
    cache_enabled_raw = await settings.get("catalog.cache.enabled", "1")
    cache_enabled = cache_enabled_raw.strip().lower() in ("1", "true", "yes", "on")

    if cache_enabled:
        raw_cached = await get_cached_catalogs_raw(vk)
        if raw_cached is not None:
            return Response(content=raw_cached, media_type="application/json")

    async with request.app.state.db_sessionmaker() as session:
        rows = await ServiceCatalogsMngr(session).list_all()
    result = [CatalogResponse.from_model(c) for c in rows if c.is_active]

    if cache_enabled:
        ttl_raw = await settings.get("cache.catalog.ttl_sec", "3600")
        ttl = int(ttl_raw) if ttl_raw and ttl_raw.isdigit() else 3600
        await set_cached_catalogs(vk, [c.model_dump() for c in result], ttl_sec=ttl)

    return result


@router.get("/services", response_model=Page[Service], summary="Services")
async def list_services(
    catalog_id: int | None = Query(default=None, description="filter by catalog"),
    include_children: bool = Query(
        default=False,
        description="include services from nested subcatalogs of catalog_id",
    ),
    q: str | None = Query(default=None, description="search query"),
    sort: str | None = Query(default=None, description="sort: popular | price_asc | price_desc | newest"),
    pp: PageParams = Depends(page_params),
    acc: UserModel | None = Depends(get_current_acc_optional),
    vk: valkey.Valkey = Depends(get_valkey_client),
    settings: SystemSettingsMngr = Depends(get_settings_reader),
    mngr: ServiceMngr = Depends(get_service_mngr),
    keys_mngr: ServiceKeysMngr = Depends(get_servicekeys_mngr),
) -> Page[Service] | Response:
    """Активные услуги каталога (опц. в рамках одного каталога), постранично."""
    await require_catalog_access(acc, settings)
    step_raw = await settings.get("catalog.public.limit_step", "10")
    step = int(step_raw) if step_raw and step_raw.isdigit() else 10

    if acc is None:
        guest_raw = await settings.get("catalog.limit_max_guest", "20")
        max_limit = int(guest_raw) if guest_raw and guest_raw.isdigit() else 20
    else:
        auth_raw = await settings.get("catalog.limit_max_auth", "100")
        max_limit = int(auth_raw) if auth_raw and auth_raw.isdigit() else 100

    effective_limit = normalize_public_limit(pp.limit, max_limit=max_limit, step=step)

    cache_enabled_raw = await settings.get("catalog.cache.enabled", "1")
    cache_enabled = cache_enabled_raw.strip().lower() in ("1", "true", "yes", "on")

    catalog_ids: list[int] | None = None
    if catalog_id is not None and include_children:
        catalog_ids = await _catalog_subtree_ids(mngr, catalog_id)

    # Если кэширование выключено в настройках или есть поиск/сортировка — идём напрямую в PostgreSQL
    if not cache_enabled or (q and q.strip()) or sort or include_children:
        stmt = select(ServiceModel).where(ServiceModel.is_active.is_(True))
        if catalog_ids is not None:
            stmt = stmt.where(ServiceModel.catalog_id.in_(catalog_ids))
        elif catalog_id is not None:
            stmt = stmt.where(ServiceModel.catalog_id == catalog_id)
        if q and q.strip():
            term = f"%{q.strip()}%"
            stmt = stmt.where(
                ServiceModel.name.ilike(term)
                | ServiceModel.description.ilike(term)
                | ServiceModel.slug.ilike(term)
            )
        if sort == "price_asc":
            stmt = stmt.order_by(ServiceModel.price.asc(), ServiceModel.id.asc())
        elif sort == "price_desc":
            stmt = stmt.order_by(ServiceModel.price.desc(), ServiceModel.id.desc())
        elif sort == "newest":
            stmt = stmt.order_by(ServiceModel.id.desc())
        else:
            stmt = stmt.order_by(ServiceModel.id.asc())

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await mngr.s.scalars(count_stmt)).one()
        slice_stmt = (
            stmt.offset(pp.offset).limit(effective_limit)
        )
        models = (await mngr.s.scalars(slice_stmt)).all()
        items = await _apply_stock_overlay(
            [Service.from_model(m) for m in models],
            session=mngr.s,
            vk=vk,
            settings=settings,
            use_cache=False,
        )
        has_more = (pp.offset + effective_limit) < total
        return Page(
            items=items,
            total=total,
            limit=effective_limit,
            offset=pp.offset,
            has_more=has_more,
        )

    ttl_raw = await settings.get("cache.catalog.ttl_sec", "3600")
    ttl = int(ttl_raw) if ttl_raw and ttl_raw.isdigit() else 3600

    page_raw = await get_cached_catalog_page(
        vk, catalog_id, effective_limit, pp.offset
    )
    if page_raw is not None:
        return Response(content=page_raw, media_type="application/json")

    # 1. Уровень 1: Индекс ID активных услуг каталога (Valkey)
    ids = await get_cached_catalog_ids(vk, catalog_id)
    if ids is None:
        stmt = select(ServiceModel.id).where(ServiceModel.is_active.is_(True))
        if catalog_id is not None:
            stmt = stmt.where(ServiceModel.catalog_id == catalog_id)
        stmt = stmt.order_by(ServiceModel.id)
        rows = await mngr.s.scalars(stmt)
        ids = list(rows)
        await set_cached_catalog_ids(vk, catalog_id, ids, ttl_sec=ttl)

    total = len(ids)
    slice_ids = ids[pp.offset : pp.offset + effective_limit]
    has_more = (pp.offset + effective_limit) < total

    if not slice_ids:
        return Page(
            items=[],
            total=total,
            limit=effective_limit,
            offset=pp.offset,
            has_more=False,
        )

    # 2. Уровень 2: Пакетный MGET сущностей из Valkey
    cached_entities, missing_ids = await get_cached_service_entities(vk, slice_ids)

    # 3. Если каких-то карточек ещё нет в кэше — догружаем только их
    if missing_ids:
        stmt_missing = select(ServiceModel).where(ServiceModel.id.in_(missing_ids))
        missing_models_rows = await mngr.s.scalars(stmt_missing)
        missing_models = {m.id: m for m in missing_models_rows}
        missing_to_cache: dict[int, dict[str, Any]] = {}

        for mid in missing_ids:
            model = missing_models.get(mid)
            if model is not None:
                svc = Service.from_model(model)
                dump = _static_service_dump(svc)
                cached_entities[mid] = dump
                missing_to_cache[mid] = dump

        if missing_to_cache:
            await set_cached_service_entities(vk, missing_to_cache, ttl_sec=ttl)

    items = [
        Service.model_validate(cached_entities[sid])
        for sid in slice_ids
        if sid in cached_entities
    ]
    items = await _apply_stock_overlay(
        items,
        session=mngr.s,
        vk=vk,
        settings=settings,
        use_cache=True,
    )

    page = Page(
        items=items,
        total=total,
        limit=effective_limit,
        offset=pp.offset,
        has_more=has_more,
    )
    # Страницы с key-товарами не кэшируем готовым JSON: статус наличия
    # зависит от остатков и резервов ключей и накладывается на чтении.
    if not any(svc.delivery == Delivery.KEY for svc in items):
        await set_cached_catalog_page(
            vk,
            catalog_id,
            effective_limit,
            pp.offset,
            page.model_dump(mode="json"),
            ttl_sec=ttl,
        )
    return page


@router.get(
    "/services/by-slug/{slug}",
    response_model=Service,
    summary="Service details by slug",
    dependencies=[Depends(rate_limit("catalog.read", LimitKind.DEFAULT))],
)
async def get_service_by_slug(
    request: Request,
    response: Response,
    slug: str,
    promo: str | None = Query(
        default=None, description="Preview discount for this promo code"
    ),
    acc: UserModel | None = Depends(get_current_acc_optional),
    mngr: ServiceMngr = Depends(get_service_mngr),
    keys_mngr: ServiceKeysMngr = Depends(get_servicekeys_mngr),
    promo_mngr: PromoCodesMngr = Depends(get_promo_mngr),
    settings: SystemSettingsMngr = Depends(get_settings_reader),
    vk: valkey.Valkey = Depends(get_valkey_client),
) -> Service:
    """Получить активную услугу по slug (для slug-маршрутов витрины)."""
    await require_catalog_access(acc, settings)
    svc = await mngr.get_active_by_slug(slug)
    return await _serve_public_service(
        request,
        response,
        svc_model=svc,
        promo=promo,
        acc=acc,
        keys_mngr=keys_mngr,
        promo_mngr=promo_mngr,
        settings=settings,
        vk=vk,
    )


@router.get(
    "/services/{service_id}",
    response_model=Service,
    summary="Service details",
    dependencies=[Depends(rate_limit("catalog.read", LimitKind.DEFAULT))],
)
async def get_service(
    request: Request,
    response: Response,
    service_id: int,
    promo: str | None = Query(
        default=None, description="Preview discount for this promo code"
    ),
    acc: UserModel | None = Depends(get_current_acc_optional),
    mngr: ServiceMngr = Depends(get_service_mngr),
    keys_mngr: ServiceKeysMngr = Depends(get_servicekeys_mngr),
    promo_mngr: PromoCodesMngr = Depends(get_promo_mngr),
    settings: SystemSettingsMngr = Depends(get_settings_reader),
    vk: valkey.Valkey = Depends(get_valkey_client),
) -> Service:
    """Получить активную услугу по идентификатору."""
    await require_catalog_access(acc, settings)
    svc = await mngr.get_active(service_id)
    return await _serve_public_service(
        request,
        response,
        svc_model=svc,
        promo=promo,
        acc=acc,
        keys_mngr=keys_mngr,
        promo_mngr=promo_mngr,
        settings=settings,
        vk=vk,
    )


__all__ = ["router"]
