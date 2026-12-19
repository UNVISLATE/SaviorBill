"""Админ: ключи конкретной услуги (/api/v1/admin/services/{id}/keys)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
import valkey.asyncio as valkey
from sqlalchemy import select

from dependencies.catalog import (
    ServiceKeysMngr,
    ServiceMngr,
    get_service_mngr,
    get_servicekeys_mngr,
)
from dependencies.rbac import require_perm
from dependencies.settings import SystemSettingsMngr, get_settings_reader
from dependencies.valkey import get_valkey_client
from models.service_keys import (
    resolve_key_pool,
    tier_codes_for_service,
    tier_title_for_service,
)
from schemas.page import Page
from schemas.service_keys import (
    ServiceKeyOut,
    ServiceKeyRevealOut,
    ServiceKeysImportIn,
    ServiceKeysImportOut,
    ServiceStockOut,
    ServiceStockPoolOut,
)
from services.key_stock import (
    admin_stock_status,
    invalidate_stock,
    query_pool_counts,
)
from utils.pagination import PageParams, apply_sort, page_params, paginate, sort_param

router = APIRouter()

_KEY_SORT_FIELDS = {"id", "created_at", "is_used", "used_at"}


async def _get_service_or_404(service_id: int, svc_mngr: ServiceMngr):
    service = await svc_mngr.by_id(service_id)
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "service not found")
    return service


def _pool_or_400(
    service,
    pool_key: str | None,
    tier_code: str | None,
    *,
    required: bool = False,
) -> str | None:
    try:
        return resolve_key_pool(service, pool_key, tier_code, required=required)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


async def build_service_stock(
    service,
    session,  # noqa: ANN001 - AsyncSession
    threshold: int,
    *,
    pool_filter: str | None = None,
) -> ServiceStockOut:
    """Собрать остатки услуги по пулам (с фильтром или агрегированно)."""
    counts = await query_pool_counts(session, [service.id])
    if tier_codes_for_service(service):
        all_pools = tier_codes_for_service(service)
        selected = [pool_filter] if pool_filter is not None else all_pools
        tiered = True
    else:
        all_pools = [""]
        selected = [""]
        tiered = False

    pools: list[ServiceStockPoolOut] = []
    for pool in selected:
        row = counts.get((service.id, pool)) or {}
        available = int(row.get("available", 0) or 0)
        pools.append(
            ServiceStockPoolOut.build(
                pool_key=pool,
                tier_code=(pool or None) if tiered else None,
                tier_title=tier_title_for_service(service, pool) if tiered else None,
                available=available,
                used=int(row.get("used", 0) or 0),
                total=int(row.get("total", 0) or 0),
                threshold=threshold,
            )
        )

    price_type = getattr(service, "price_type", "fixed") or "fixed"
    if tiered and pool_filter is None:
        available = sum(p.available for p in pools)
        used = sum(p.used for p in pools)
        total = sum(p.total for p in pools)
        if not pools or all(p.out_of_stock for p in pools):
            status_str = "out_of_stock"
        elif any(p.stock_status != "ok" for p in pools) or available < threshold:
            status_str = "low"
        else:
            status_str = "ok"
        return ServiceStockOut(
            service_id=service.id,
            available=available,
            out_of_stock=status_str == "out_of_stock",
            price_type=price_type,
            pool_key="",
            stock_status=status_str,
            threshold=threshold,
            pools=pools,
        )

    pool = pools[0] if pools else None
    available = pool.available if pool else 0
    return ServiceStockOut(
        service_id=service.id,
        available=available,
        out_of_stock=available == 0,
        price_type=price_type,
        pool_key=pool.pool_key if pool else "",
        stock_status=(
            pool.stock_status
            if pool is not None
            else admin_stock_status(available, threshold)
        ),
        threshold=threshold,
        pools=pools,
    )


@router.get(
    "/{service_id}/keys",
    response_model=Page[ServiceKeyOut],
    dependencies=[Depends(require_perm("services.keys.read"))],
    summary="Service keys",
    description=f"`sort` accepts {'/'.join(sorted(_KEY_SORT_FIELDS))}. No "
    "text search - key values are secrets and never exposed unmasked here. "
    "`pool_key`/`tier_code` filter keys of a single pool.",
)
async def list_keys(
    service_id: int,
    pool_key: str | None = Query(default=None, max_length=64),
    tier_code: str | None = Query(default=None, max_length=64),
    pp: PageParams = Depends(page_params),
    sort: str | None = Depends(sort_param),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    mngr: ServiceKeysMngr = Depends(get_servicekeys_mngr),
) -> Page[ServiceKeyOut]:
    from models.service_keys import ServiceKeysModel

    service = await _get_service_or_404(service_id, svc_mngr)
    selected_pool = _pool_or_400(service, pool_key, tier_code)

    stmt = select(ServiceKeysModel).where(ServiceKeysModel.service_id == service_id)
    if selected_pool is not None:
        stmt = stmt.where(ServiceKeysModel.pool_key == selected_pool)
    stmt = apply_sort(stmt, ServiceKeysModel, sort, _KEY_SORT_FIELDS)
    if sort is None:
        stmt = stmt.order_by(ServiceKeysModel.id)
    items, total, has_more = await paginate(
        mngr.s, stmt, ServiceKeyOut.from_model, limit=pp.limit, offset=pp.offset
    )
    return Page(
        items=items, total=total, limit=pp.limit, offset=pp.offset, has_more=has_more
    )


@router.get(
    "/{service_id}/keys/stock",
    response_model=ServiceStockOut,
    dependencies=[Depends(require_perm("services.keys.read"))],
    summary="Key stock",
    description="Stock for every pool/tariff; optional `pool_key`/`tier_code` filter.",
)
async def keys_stock(
    service_id: int,
    pool_key: str | None = Query(default=None, max_length=64),
    tier_code: str | None = Query(default=None, max_length=64),
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    mngr: ServiceKeysMngr = Depends(get_servicekeys_mngr),
    settings: SystemSettingsMngr = Depends(get_settings_reader),
) -> ServiceStockOut:
    service = await _get_service_or_404(service_id, svc_mngr)
    selected_pool = _pool_or_400(service, pool_key, tier_code)
    threshold = await settings.get_int("service.keys_low_threshold", 5) or 5
    return await build_service_stock(
        service, mngr.s, int(threshold), pool_filter=selected_pool
    )


@router.get(
    "/{service_id}/keys/{key_id}/reveal",
    response_model=ServiceKeyRevealOut,
    dependencies=[Depends(require_perm("ownersec.servicekeys.read"))],
    summary="Reveal key",
    description="Return the decrypted key value. Requires ownersec.servicekeys.read.",
)
async def reveal_key(
    service_id: int,
    key_id: int,
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    mngr: ServiceKeysMngr = Depends(get_servicekeys_mngr),
) -> ServiceKeyRevealOut:
    await _get_service_or_404(service_id, svc_mngr)
    key = await mngr.by_id(key_id)
    if key is None or key.service_id != service_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "key not found")
    return ServiceKeyRevealOut(id=key.id, value=mngr.reveal(key))


@router.post(
    "/{service_id}/keys/import",
    response_model=ServiceKeysImportOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_perm("services.keys.create"))],
    summary="Import keys",
    description="Import plaintext keys into the default pool (fixed) or selected tier pool.",
)
async def import_keys(
    service_id: int,
    body: ServiceKeysImportIn,
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    mngr: ServiceKeysMngr = Depends(get_servicekeys_mngr),
    vk: valkey.Valkey = Depends(get_valkey_client),
) -> ServiceKeysImportOut:
    service = await _get_service_or_404(service_id, svc_mngr)
    pool = _pool_or_400(service, body.pool_key, body.tier_code, required=True)
    created, skipped = await mngr.create_batch(service_id, body.values, pool_key=pool)
    await mngr.s.commit()
    await invalidate_stock(vk, service_id, pool)
    return ServiceKeysImportOut(
        added=len(created),
        skipped=skipped,
        keys=[ServiceKeyOut.from_model(k) for k in created],
    )


@router.delete(
    "/{service_id}/keys/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_perm("services.keys.delete"))],
    summary="Delete key",
)
async def delete_key(
    service_id: int,
    key_id: int,
    svc_mngr: ServiceMngr = Depends(get_service_mngr),
    mngr: ServiceKeysMngr = Depends(get_servicekeys_mngr),
    vk: valkey.Valkey = Depends(get_valkey_client),
) -> None:
    await _get_service_or_404(service_id, svc_mngr)
    key = await mngr.by_id(key_id)
    if key is None or key.service_id != service_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "key not found")
    pool = str(key.pool_key or "")
    await mngr.delete(key_id)
    await mngr.s.commit()
    await invalidate_stock(vk, service_id, pool)


__all__ = ["build_service_stock", "router"]
